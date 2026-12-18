"""Tests of the job catalog core (``pai.edh.catalog``).

- The built-in catalog compiles without findings, the committed lock is current (the golden lock), and every
  entry's digest equals Terraform's ``sha256(jsonencode(compiled))``.
- Strict YAML, canonical JSON and the JSON Schema subset behave as documented.
- Every validation rule is tested in both directions: the built-ins pass it, and a synthetic catalog that breaks it
  is refused with that rule's finding.
- ``extends``, overlays (the example overlay's effective lock is a golden file), versions and pipelines.
- The search path, the lock checks at load time, presets and values, input binding, the request environment (a
  golden file per built-in), run ids and the output layout, and readiness per backend (a golden matrix).

Synthetic catalogs are copies of the built-in one with one change, written as JSON, which is valid YAML 1.2. Golden
files live in ``tests/edh/fixtures/catalog``; ``PAI_UPDATE_GOLDEN=1`` rewrites them.
"""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import stat
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

import pai.edh.catalog as catalog
from pai.edh.catalog import canonical, compiler, names, readiness as rd, runs, schema, values
from pai.edh.catalog import yamlstrict
from pai.edh.catalog.__main__ import main as catalog_main

REPO = Path(__file__).resolve().parents[2]
CATALOG = REPO / "edh-on-aws" / "catalog"
LOCK_PATH = CATALOG / "catalog.lock.json"
OVERLAY = CATALOG / "examples" / "overlay"
GOLDEN = Path(__file__).parent / "fixtures" / "catalog"
UPDATE = os.environ.get("PAI_UPDATE_GOLDEN") == "1"
NOW = datetime(2026, 12, 18, 9, 12, 5, tzinfo=timezone.utc)
DEPLOY = {"outputs.bucket": "example-checkpoints-bucket", "foundation.datasets_bucket": "example-datasets-bucket",
          "foundation.models_bucket": "example-models-bucket"}
DIGEST_A = "sha256:" + "a" * 64

ON_BY_DEFAULT = {"gpu-check", "gpu-check-gr00t", "isaac-lab-ppo", "gr00t-n17-finetune", "arena-g1-velocity-eval",
                 "arena-smoke"}
OFF_BY_DEFAULT = {"gr00t-n17-finetune-4gpu", "gr00t-n16-finetune", "arena-g1-dex3-eval", "cosmos3-nano-generate"}
MATURITY = {"gpu-check": "preview", "gpu-check-gr00t": "preview", "isaac-lab-ppo": "preview",
            "gr00t-n17-finetune": "preview", "gr00t-n17-finetune-4gpu": "experimental",
            "gr00t-n16-finetune": "experimental", "arena-g1-velocity-eval": "preview",
            "arena-g1-dex3-eval": "needs-change", "arena-smoke": "preview", "cosmos3-nano-generate": "needs-change"}


# ---------------------------------------------------------------------------------------------------- helpers

def golden(name: str, data) -> None:
    path = GOLDEN / name
    text = json.dumps(data, indent=2, sort_keys=True) + "\n"
    if UPDATE:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return
    assert path.is_file(), f"golden file {name} is missing: run with PAI_UPDATE_GOLDEN=1"
    assert json.loads(path.read_text()) == json.loads(text), f"{name} differs from the golden file (PAI_UPDATE_GOLDEN=1)"


@pytest.fixture(scope="module")
def built():
    result = compiler.compile_catalog(root=REPO)
    assert result.ok, compiler.describe_findings(result.findings)
    return result


@pytest.fixture(scope="module")
def lock():
    return catalog.load_lock(LOCK_PATH)


def source(entry_id: str) -> dict:
    return yamlstrict.load_file(CATALOG / "entries" / f"{entry_id}.yaml")[0]


def make_catalog(tmp_path: Path, edits: dict | None = None, *, catalog_edit=None, pipelines: dict | None = None,
                 remove=(), add: dict | None = None) -> Path:
    """A copy of the built-in catalog. ``edits`` maps entry ids to functions that change the parsed source in place."""
    dst = tmp_path / "catalog"
    shutil.copytree(CATALOG, dst, ignore=shutil.ignore_patterns("catalog.lock.json", "examples", "job-layer"))
    for entry_id, edit in (edits or {}).items():
        data = source(entry_id)
        edit(data)
        (dst / "entries" / f"{entry_id}.yaml").write_text(json.dumps(data, indent=2))
    for entry_id, data in (add or {}).items():
        (dst / "entries" / f"{entry_id}.yaml").write_text(json.dumps(data, indent=2))
    if catalog_edit:
        data = yamlstrict.load_file(CATALOG / "catalog.yaml")[0]
        catalog_edit(data)
        (dst / "catalog.yaml").write_text(json.dumps(data, indent=2))
    for pipeline_id, edit in (pipelines or {}).items():
        data = yamlstrict.load_file(CATALOG / "pipelines" / f"{pipeline_id}.yaml")[0]
        edit(data)
        (dst / "pipelines" / f"{pipeline_id}.yaml").write_text(json.dumps(data, indent=2))
    for relative in remove:
        (dst / relative).unlink()
    return dst


def compile_dir(directory: Path, overlays=(), previous=None):
    return compiler.compile_catalog(builtin=directory, overlays=overlays, root=REPO, previous=previous)


def rules_of(result) -> list:
    return [(f.rule, f.message) for f in result.errors]


def assert_refused(result, rule: str, fragment: str) -> None:
    assert not result.ok
    hits = [m for r, m in rules_of(result) if r == rule and fragment in m]
    assert hits, f"expected a {rule!r} finding with {fragment!r}, got: {rules_of(result)}"


def make_overlay(tmp_path: Path, overlay: dict | None = None, entries: dict | None = None,
                 pipelines: dict | None = None, name: str = "team-catalog") -> Path:
    directory = tmp_path / name
    (directory / "entries").mkdir(parents=True)
    head = {"apiVersion": "pai.edh/job-catalog-v1", "kind": "Overlay"}
    head.update(overlay or {})
    (directory / "overlay.yaml").write_text(json.dumps(head))
    for entry_id, data in (entries or {}).items():
        (directory / "entries" / f"{entry_id}.yaml").write_text(json.dumps(data))
    for pipeline_id, data in (pipelines or {}).items():
        (directory / "pipelines").mkdir(exist_ok=True)
        (directory / "pipelines" / f"{pipeline_id}.yaml").write_text(json.dumps(data))
    return directory


def child(entry_id: str, parent: str, **fields) -> dict:
    data = {"apiVersion": "pai.edh/job-catalog-v1", "kind": "Workload", "id": entry_id, "extends": parent,
            "version": 1, "title": f"{entry_id} title"}
    data.update(fields)
    return data


# ---------------------------------------------------------------------------------- the built-in catalog, the lock

def test_the_builtin_catalog_compiles_without_findings(built):
    assert built.findings == []
    assert set(built.lock["entries"]) == ON_BY_DEFAULT | OFF_BY_DEFAULT
    assert set(built.lock["pipelines"]) == {"g1-velocity-train-eval", "gr00t-n17-g1-train-eval"}


def test_the_committed_lock_is_current(built):
    """The golden lock: recompiling the sources gives the committed file (``compile --check``)."""
    assert compiler.is_current(built.lock, LOCK_PATH), "edh-on-aws/catalog/catalog.lock.json is stale: recompile it"
    assert LOCK_PATH.read_text() == compiler.lock_text({**built.lock,
                                                        "generated_by": json.loads(LOCK_PATH.read_text())["generated_by"]})


def test_entries_are_on_or_off_and_as_mature_as_the_catalog_design_says(lock):
    assert {e for e in lock.entries if lock.entries[e].enabled_by_default} == ON_BY_DEFAULT
    assert {e: lock.entries[e].maturity for e in lock.entries} == MATURITY
    assert lock.pipelines["g1-velocity-train-eval"].enabled_by_default is True
    assert lock.pipelines["gr00t-n17-g1-train-eval"].enabled_by_default is False  # until arena-g1-dex3-eval is on
    assert not lock.entries["cosmos3-nano-generate"].declares("batch") and lock.entries["cosmos3-nano-generate"].declares("eks")
    assert not lock.entries["gpu-check-gr00t"].declares("eks")
    assert lock.entries["arena-g1-velocity-eval"].declares("local") and not lock.entries["arena-g1-velocity-eval"].offers("local")


def test_every_digest_is_the_sha256_of_the_canonical_compiled_entry(lock):
    data = json.loads(LOCK_PATH.read_text())
    for section in ("entries", "pipelines"):
        for item_id, item in data[section].items():
            assert item["digest"] == "sha256:" + canonical.sha256_hex(canonical.canonical_json(item["compiled"])), item_id
    for entry in lock.entries.values():
        assert entry.marker == f"v1/{entry.version}/{entry.digest[7:19]}"
    assert data["catalog_digest"] == canonical.catalog_digest(data)
    assert data["base"] is None and data["disabled"] == []


@pytest.mark.skipif(shutil.which("terraform") is None, reason="terraform is not installed")
def test_terraform_jsonencode_gives_the_same_digests(tmp_path):
    """The parity the infra precondition relies on: sha256(jsonencode(entry.compiled)) == entry.digest."""
    shutil.copy(LOCK_PATH, tmp_path / "lock.json")
    (tmp_path / "main.tf").write_text(
        'locals {\n  lock = jsondecode(file("${path.module}/lock.json"))\n'
        '  ok = concat([for id, e in local.lock.entries : id if "sha256:${sha256(jsonencode(e.compiled))}" != e.digest],\n'
        '              [for id, p in local.lock.pipelines : id if "sha256:${sha256(jsonencode(p.compiled))}" != p.digest])\n}\n')
    answer = subprocess.run(["terraform", "console"], input="jsonencode(local.ok)\n", cwd=tmp_path, capture_output=True,
                            text=True, timeout=120, env={**os.environ, "TF_IN_AUTOMATION": "1", "CHECKPOINT_DISABLE": "1"})
    assert answer.returncode == 0, answer.stderr
    assert json.loads(json.loads(answer.stdout.strip())) == [], "entries whose Terraform digest differs"


def test_the_lock_matches_its_schema_and_every_schema_keyword_is_known():
    registry = schema.Registry.from_dir(CATALOG / "schema")
    assert registry.check_keywords() == []
    assert len(registry.documents) == 10
    assert catalog.validate_lock_file(LOCK_PATH) == []


def test_extends_merges_maps_replaces_lists_and_removes_backends(lock):
    gr00t_check = lock.entries["gpu-check-gr00t"].compiled
    assert gr00t_check["backends"]["batch"] == {"component": "gr00t", "retry_on_host_failure": True}  # inherited flag
    assert gr00t_check["backends"]["eks"] is False and gr00t_check["backends"]["preferred"] == ["batch"]
    assert gr00t_check["entrypoint"]["entrypoint"] == ["/bin/bash", "-c"] and len(gr00t_check["entrypoint"]["cmd"]) == 1
    assert gr00t_check["image"]["requires_contract"] is True and gr00t_check["enabled_by_default"] is True
    assert lock.entries["gpu-check-gr00t"].extends == "gpu-check"
    four = lock.entries["gr00t-n17-finetune-4gpu"]
    assert four.resources == {**lock.entries["gr00t-n17-finetune"].resources, "gpus": 4, "vcpus": 48, "memory_mib": 180000}
    assert four.compiled["presets"]["smoke"] == {"settings": {"max_steps": 15, "batch_size": 8, "grad_accum_steps": 2},
                                                  "max_runtime": "1h", "expected": {"duration": None, "source": "unknown"}}
    assert four.preset("smoke").note == "Not run yet on 4 GPUs." and four.compiled["backends"]["local"] is False
    assert four.compiled["rules"] == lock.entries["gr00t-n17-finetune"].compiled["rules"]


def test_cmd_from_and_constants_from_are_imported_and_listed_as_sources(lock):
    smoke = lock.entries["arena-smoke"]
    jobdef = json.loads((REPO / "isaac-lab-arena-on-aws/arena-test/arena-smoke-a-jobdef.json").read_text())
    assert smoke.command == jobdef["containerProperties"]["command"]
    assert smoke.constants == {e["name"]: e["value"] for e in jobdef["containerProperties"]["environment"]}
    listed = {s["path"]: s["sha256"] for s in lock.data["sources"]}
    path = "isaac-lab-arena-on-aws/arena-test/arena-smoke-a-jobdef.json"
    assert listed[path] == canonical.file_sha256(REPO / path)
    assert "edh-on-aws/catalog/entries/arena-smoke.yaml" in listed


def test_documentation_texts_stay_out_of_the_digest(tmp_path, built):
    def edit_texts(d):
        d["title"] = "Isaac Lab PPO with another title"
        d["settings"]["task"]["help"] = "Another help text."
        d["presets"]["smoke"]["note"] = "Another note."
    texts = compile_dir(make_catalog(tmp_path / "a", {"isaac-lab-ppo": edit_texts}))
    assert texts.ok
    assert texts.lock["entries"]["isaac-lab-ppo"]["digest"] == built.lock["entries"]["isaac-lab-ppo"]["digest"]
    assert texts.lock["entries"]["isaac-lab-ppo"]["docs"]["title"] == "Isaac Lab PPO with another title"
    changed = compile_dir(make_catalog(tmp_path / "b", {"isaac-lab-ppo": lambda d: d["settings"]["num_envs"].update(default=2048)}))
    assert changed.lock["entries"]["isaac-lab-ppo"]["digest"] != built.lock["entries"]["isaac-lab-ppo"]["digest"]


def test_the_derived_values_are_computed_once_for_every_reader(lock):
    ppo = lock.entries["isaac-lab-ppo"]
    derived = ppo.compiled["derived"]
    assert derived["runtime"] == {"max_runtime_s": 28800, "startup_s": 900, "upload_grace_s": None, "default_runtime_s": 1800}
    assert derived["portal_env"] == [{"name": "TASK", "value": "Isaac-Velocity-Flat-G1-v0"},
                                     {"name": "NUM_ENVS", "value": "256"}, {"name": "MAX_ITERATIONS", "value": "10"},
                                     {"name": "FRAMEWORK", "value": "rsl_rl"}]
    contract = derived["contract"]
    assert contract["records"] == "{records.uri}" and contract["outputs"]["bucket"] == "{outputs.bucket}"
    assert contract["outputs"]["base"] == "edh-runs/isaac-lab-ppo" and contract["record_env"][:2] == ["TASK", "NUM_ENVS"]
    assert contract["max_runtime_s"] == 28800 and contract["default_runtime_s"] == 1800 and contract["startup_s"] == 900
    assert contract["observe"]["progress"].startswith("Learning iteration")
    n17 = lock.entries["gr00t-n17-finetune"].compiled["derived"]
    assert n17["input_defaults"] == [{"name": "DATASET_S3_URI", "value": "{adoption.gr00t_n17_dataset}"}]
    assert {"name": "TUNE_VISUAL", "value": "0"} in n17["portal_env"]
    assert lock.entries["gpu-check-gr00t"].compiled["derived"]["contract"]["entrypoint"] == ["/bin/bash", "-c"]
    assert lock.adoption_values["gr00t_n17_dataset"] == ["gr00t-n17-finetune", "gr00t-n17-finetune-4gpu"]


def test_kinds_list_their_producers_and_consumers(lock):
    assert lock.kinds["rl-checkpoint"]["producers"] == ["isaac-lab-ppo"]
    assert lock.kinds["rl-checkpoint"]["consumers"] == ["arena-g1-velocity-eval"]
    assert lock.kinds["gr00t-checkpoint"]["producers"] == ["gr00t-n16-finetune", "gr00t-n17-finetune",
                                                           "gr00t-n17-finetune-4gpu"]
    assert [e.id for e in lock.producers("gr00t-checkpoint")] == lock.kinds["gr00t-checkpoint"]["producers"]


def test_the_catalog_digest_covers_entries_pipelines_images_scopes_and_kinds(built):
    data = copy.deepcopy(built.lock)
    base = canonical.catalog_digest(data)
    for change in (lambda d: d["images"]["isaac-lab"].update(tag="other"),
                   lambda d: d["scopes"]["datasets"].update(prefix="x/"),
                   lambda d: d["kinds"]["video"]["attributes"].append("fps"),
                   lambda d: d["pipelines"]["g1-velocity-train-eval"].update(digest=DIGEST_A)):
        changed = copy.deepcopy(data)
        change(changed)
        assert canonical.catalog_digest(changed) != base
    docs_only = copy.deepcopy(data)
    docs_only["kinds"]["video"]["doc"] = "other text"
    assert canonical.catalog_digest(docs_only) == base


def test_the_lock_holds_no_secret_and_no_environment_value():
    text = LOCK_PATH.read_text()
    assert not names.SECRET_VALUE_RE.search(text)
    assert not re.search(r"(?<![\w.])[0-9]{12}(?![\w.])", text)  # the repository's account-id rule
    assert not re.search(r"arn:aws|amazonaws\.com|\b(?:us|eu|ap|sa|ca)-[a-z]+-[0-9]\b", text)
    data = json.loads(text)
    for entry in data["entries"].values():
        for name, value in entry["compiled"]["constants"].items():
            assert names.environment_literal(value) is None, name


# --------------------------------------------------------------------------------------------------- strict YAML

@pytest.mark.parametrize("plain", ["yes", "No", "ON", "off", "y", "N", "0755", "0o17", "0x1F", "0b101", "1_000",
                                   "1:30", "2024-01-01", "1.5", "1e3", ".inf", "-.Inf", ".nan", "="])
def test_yaml_1_1_forms_and_floats_are_refused(plain):
    with pytest.raises(yamlstrict.YamlSourceError) as info:
        yamlstrict.load(f"key: {plain}\n", "x.yaml")
    assert info.value.line == 1 and info.value.exit_code == 9
    assert yamlstrict.load(f"key: '{plain}'\n")[0] == {"key": plain}  # quoted, it is a string


def test_yaml_core_types_resolve_as_in_yaml_1_2():
    data, lines = yamlstrict.load("a: null\nb: ~\nc:\nd: true\ne: False\nf: 12\ng: -3\nh: 0\ni: s3://bucket/key:1\n"
                                  "j: 3.0.0-beta2-g1\nk: '01'\nl: [x, 2, true]\nm: {nn: o}\np: >-\n  one\n  two\nq: |\n  x\n")
    assert data == {"a": None, "b": None, "c": None, "d": True, "e": False, "f": 12, "g": -3, "h": 0,
                    "i": "s3://bucket/key:1", "j": "3.0.0-beta2-g1", "k": "01", "l": ["x", 2, True], "m": {"nn": "o"},
                    "p": "one two", "q": "x\n"}
    assert lines["/f"] == 6 and lines["/m/nn"] == 13


@pytest.mark.parametrize("text, fragment", [
    ("a: 1\na: 2\n", "duplicate key 'a' (first on line 1)"),
    ("a: &x 1\nb: *x\n", "anchors"),
    ("a: !!str 1\n", "explicit tags"),
    ("%YAML 1.1\n---\na: 1\n", "directives"),
    ("a: 1\n---\nb: 2\n", "one YAML document"),
    ("? [a, b]\n: 1\n", "keys must be strings"),
    ("1: a\n", "keys must be strings"),
    ("<<: {a: 1}\n", "merge keys"),
    ("", "empty"),
    ("- a\n", "top level must be a mapping"),
    ("a: [1, 2\n", "expected"),
])
def test_yaml_structures_outside_the_strict_subset_are_refused(text, fragment):
    with pytest.raises(yamlstrict.YamlSourceError) as info:
        yamlstrict.load(text, "x.yaml")
    assert fragment in info.value.message


# ------------------------------------------------------------------------------------------------ canonical JSON

def test_canonical_json_is_sorted_compact_ascii_and_escapes_html_characters():
    value = {"b": [1, -2, None, True], "a": "x<y>&z\n\t", "c": {}}
    text = canonical.canonical_json(value)
    assert text == '{"a":"x\\u003cy\\u003e\\u0026z\\n\\t","b":[1,-2,null,true],"c":{}}'
    assert canonical.digest(value) == "sha256:" + canonical.sha256_hex(text)
    assert canonical.short("sha256:" + "ab" * 32) == "ab" * 6


@pytest.mark.parametrize("value, fragment", [
    ({"x": 1.5}, "no floats"), ({"x": "caf\u00e9"}, "non-ASCII"), ({"x": "a\rb"}, "control character"),
    ({"x": "\x7f"}, "DEL"), ({1: "x"}, "non-string key"), ({"x": b"bytes"}, "unsupported type"),
])
def test_canonical_json_refuses_what_terraform_would_encode_differently(value, fragment):
    with pytest.raises(ValueError) as info:
        canonical.canonical_json(value)
    assert fragment in str(info.value)


# ------------------------------------------------------------------------------------------------ the schema subset

def test_the_schema_subset_uses_json_semantics():
    registry = schema.Registry([{"$id": "urn:t", "type": "object", "additionalProperties": False, "properties": {
        "i": {"type": "integer"}, "f": {"const": False}, "u": {"type": "array", "uniqueItems": True},
        "p": {"type": "string", "pattern": "^[a-z]+$"}, "o": {"oneOf": [{"const": False}, {"type": "object", "required": ["k"]}]},
        "n": {"propertyNames": {"pattern": "^[a-z]+$"}}, "r": {"$ref": "urn:u#/$defs/x"}}}])
    registry.add({"$id": "urn:u", "$defs": {"x": {"enum": ["a", "b"]}}})
    assert registry.validate({"i": 1, "f": False, "u": [1, True], "p": "abc", "o": {"k": 1}, "n": {"ab": 1}, "r": "a"},
                             "urn:t") == []
    problems = dict(registry.validate({"i": True, "f": 0, "u": [1, 1], "p": "abc\n", "o": {}, "n": {"A": 1}, "r": "c",
                                       "z": 1}, "urn:t"))
    assert "must be an integer" in problems["/i"] and "must be false" in problems["/f"]
    assert "more than once" in problems["/u"] and "does not match" in problems["/p"]
    assert "missing required key 'k'" in problems["/o"] and "key 'A'" in problems["/n/A"]
    assert "must be one of" in problems["/r"] and "unknown key 'z'" in problems["/z"]


def test_patterns_have_strict_end_anchors():
    assert names.strict_pattern("^[a-z]+$") == "^[a-z]+\\Z"
    assert names.strict_pattern(r"^\$[$]x$") == "^\\$[$]x\\Z"
    assert names.pattern_search("^(?!latest$)[a-z]+$", "latestx") and not names.pattern_search("^(?!latest$)[a-z]+$", "latest")
    assert not names.pattern_search("^[a-z]+$", "abc\n")


RECORDS = {
    "urn:pai:edh:run-v1": {"schema": "pai.edh.run/v1", "run_id": "isaac-lab-ppo-261218-091205-7f3a",
                           "entry": {"id": "isaac-lab-ppo", "version": 1, "digest": "a" * 12, "origin": "builtin"},
                           "preset": "smoke", "settings": {"NUM_ENVS": "256"},
                           "inputs": {}, "parents": [], "rerun_of": None, "pipeline": None,
                           "backend": {"kind": "batch", "queue": "pai-dev-isaac-lab", "revision": 4},
                           "owner": {"user": "jdoe", "verified": True, "source": "edh-tag"},
                           "source": {"tool": "cli", "cli_version": "0.1.0", "git_commit": "0123456789ab", "dirty": False},
                           "price": {"hourly": 3.00424, "currency": "USD", "source": "aws-price-list"},
                           "outputs": {"uri": "s3://example-checkpoints-bucket/edh-runs/isaac-lab-ppo/x/"},
                           "created_at": "2026-12-18T09:12:05Z"},
    "urn:pai:edh:run-status-v1": {"schema": "pai.edh.run-status/v1", "run_id": "isaac-lab-ppo-261218-091205-7f3a",
                                  "state": "failed", "exit_code": 1, "kind": "exit-code", "attempt": 1,
                                  "outputs": {"partial": True, "manifest": [{"key": "partial/x", "size": 3}]},
                                  "logs": {"parts": 2, "truncated": False},
                                  "wrapper": {"version": "1", "s3_client": "boto3", "degraded": False},
                                  "updated_at": "2026-12-18T09:20:00Z"},
    "urn:pai:edh:run-index-v1": {"schema": "pai.edh.run-index/v1", "run_id": "isaac-lab-ppo-j0123456789ab",
                                 "entry": "isaac-lab-ppo", "owner": {"user": "jdoe", "verified": False},
                                 "source": "portal", "state": "running", "created_at": "2026-12-18T09:12:05Z",
                                 "ended_at": None},
    "urn:pai:edh:pipeline-run-v1": {"schema": "pai.edh.pipeline-run/v1", "prun_id": "g1-velocity-train-eval-261218-091205-0a1b",
                                    "pipeline": {"id": "g1-velocity-train-eval", "version": 1, "digest": DIGEST_A},
                                    "mode": "batch-dependencies",
                                    "steps": {"train": {"entry": "isaac-lab-ppo", "run_id": "isaac-lab-ppo-261218-091205-0a1b",
                                                        "state": "submitted", "after": []}},
                                    "created_at": "2026-12-18T09:12:05Z", "updated_at": "2026-12-18T09:12:05Z"},
    "urn:pai:edh:run-plan-v1": {"schema": "pai.edh/run-plan-v1", "run_id": "isaac-lab-ppo-261218-091205-7f3a",
                                "entry": {"id": "isaac-lab-ppo", "version": 1, "digest": DIGEST_A}, "backend": "batch",
                                "request": {"job_name": "isaac-lab-ppo-261218-091205-7f3a"},
                                "created_at": "2026-12-18T09:12:05Z", "used_by": None},
}


@pytest.mark.parametrize("schema_id", sorted(RECORDS))
def test_the_record_schemas_accept_records_and_refuse_unknown_fields(schema_id):
    registry = schema.Registry.from_dir(CATALOG / "schema")
    record = RECORDS[schema_id]
    assert registry.validate(record, schema_id) == []
    assert registry.validate({**record, "token": "x"}, schema_id), "unknown fields are refused"
    assert registry.validate({**record, "schema": "other"}, schema_id)
    assert registry.validate({**record, "run_id" if "run_id" in record else "prun_id": "Bad.Name"}, schema_id)


# ---------------------------------------------------------------------------------------------- validation rules

def _set(path, value):
    def edit(data):
        node = data
        for key in path[:-1]:
            node = node.setdefault(key, {})
        node[path[-1]] = value
    return edit


def _delete(path):
    def edit(data):
        node = data
        for key in path[:-1]:
            node = node[key]
        del node[path[-1]]
    return edit


def _apply(*edits):
    def edit(data):
        for e in edits:
            e(data)
    return edit


PPO, N17, VEL, DEX, COSMOS, CHECK = ("isaac-lab-ppo", "gr00t-n17-finetune", "arena-g1-velocity-eval",
                                     "arena-g1-dex3-eval", "cosmos3-nano-generate", "gpu-check")
RULE_CASES = [
    ("unknown key", PPO, _set(["resources", "nodes"], 2), "schema", "unknown key 'nodes'"),
    ("wrong type", PPO, _set(["version"], "1"), "schema", "must be an integer"),
    ("unknown image key", PPO, _set(["image", "key"], "isaac-sim"), "image", "unknown image key"),
    ("entrypoint override needs the contract on Batch", CHECK,
     _apply(_set(["image", "contract"], "none"), _set(["entrypoint", "entrypoint"], ["/bin/sh", "-c"])),
     "image", "needs the run contract"),
    ("requires_contract needs v1", VEL, _set(["image", "contract"], "none"), "image", "requires_contract needs contract v1"),
    ("cmd and cmd_from together", PPO, _set(["entrypoint", "cmd_from"], "x.json#/a"), "schema", "together"),
    ("placeholder in the command", PPO, _set(["entrypoint", "cmd"], ["run", "{outputs.prefix}"]), "placeholders",
     "not allowed in the command"),
    ("region in the command", PPO, _set(["entrypoint", "cmd"], ["run", "--region", "eu-west-1"]), "command",
     "AWS Region name"),
    ("Batch without vCPUs", PPO, _delete(["resources", "vcpus"]), "resources", "resources.vcpus"),
    ("shared memory above memory", PPO, _set(["resources", "shm_mib"], 70000), "resources", "larger than memory_mib"),
    ("shared memory above EKS memory", CHECK, _set(["resources", "shm_mib"], 16385), "resources", "backends.eks.memory_gib"),
    ("zero GPUs on EKS", CHECK, _set(["resources", "gpus"], 0), "resources", "at least one GPU"),
    ("multi-node", PPO, _set(["constants", "PROC_PER_NODE"], "2"), "resources", "multi-node"),
    ("node count", PPO, _set(["constants", "NUM_NODES"], "2"), "resources", "multi-node"),
    ("no cloud backend", COSMOS, _set(["backends", "eks"], False), "backends", "Batch or an EKS backend"),
    ("preferred undeclared", COSMOS, _set(["backends", "preferred"], ["batch", "eks"]), "backends", "not declared"),
    ("missing development mount", PPO, _set(["backends", "local", "dev_mounts"], [{"src": "no/such/file", "dst": "/x"}]),
     "backends", "does not exist"),
    ("preset above the limit", PPO, _set(["presets", "full", "max_runtime"], "9h"), "timeouts", "above limits.max_runtime"),
    ("limit above 24 h", N17, _set(["limits", "max_runtime"], "25h"), "timeouts", "between 60 s and 24 h"),
    ("start-up allowance too short", PPO, _set(["limits", "startup_allowance"], "2m"), "timeouts", "5 min and 2 h"),
    ("upload grace too long", PPO, _set(["limits", "upload_grace"], "20m"), "timeouts", "below half"),
    ("expected above max", PPO, _set(["presets", "smoke", "expected", "duration"], "45m"), "timeouts", "always time out"),
    ("preset below 60 s", PPO, _set(["presets", "smoke", "max_runtime"], "30s"), "timeouts", "at least 60 s"),
    ("unknown default preset", PPO, _set(["default_preset"], "tiny"), "presets", "is not one of the presets"),
    ("unknown preset setting", PPO, _set(["presets", "smoke", "settings", "envs"], 4), "presets", "unknown setting 'envs'"),
    ("preset value out of range", PPO, _set(["presets", "smoke", "settings", "num_envs"], 0), "presets", "below the minimum"),
    ("reserved PAI_ name", PPO, _set(["settings", "task", "env"], "PAI_TASK"), "env", "reserved for the platform"),
    ("reserved AWS_ name", PPO, _set(["settings", "task", "env"], "AWS_TASK"), "env", "reserved for the platform"),
    ("reserved NVIDIA_ name", PPO, _set(["settings", "task", "env"], "NVIDIA_VISIBLE_DEVICES"), "env", "reserved"),
    ("constant-only name", PPO, _set(["settings", "task", "env"], "HF_HUB_OFFLINE"), "env", "only be set as a constant"),
    ("secret-like setting name", PPO, _set(["settings", "task", "env"], "TASK_TOKEN"), "env", "looks like a secret"),
    ("secret-like setting key", PPO, _set(["settings", "api_key"], {"env": "NOTE", "type": "string"}), "settings",
     "looks like a secret"),
    ("reserved setting key", PPO, _set(["settings", "watch"], {"env": "WATCHER", "type": "string"}), "schema",
     "reserved name"),
    ("choices on a string", PPO, _set(["settings", "task", "choices"], ["a", "b"]), "settings", "does not apply"),
    ("default against the pattern", PPO, _set(["settings", "task", "default"], "Anymal"), "settings", "does not match"),
    ("min above max", PPO, _set(["settings", "num_envs", "min"], 100000), "settings", "min is above max"),
    ("flag collision", N17, _set(["settings", "max_steps", "flag"], "--dataset"), "settings", "used by both"),
    ("reserved flag", PPO, _set(["settings", "task", "flag"], "--watch"), "settings", "run option"),
    ("boolean --no- collision", N17, _set(["settings", "max_steps", "flag"], "--no-tune-visual"), "settings", "used by both"),
    ("one variable, two owners", PPO, _set(["constants", "TASK"], "x"), "env", "set by both"),
    ("reserved constant", PPO, _set(["constants", "PAI_EXTRA"], "1"), "constants", "reserved for the platform"),
    ("literal Region constant", PPO, _set(["constants", "AWS_REGION"], "eu-west-1"), "constants", "only be set to {aws.region}"),
    ("embedded deploy placeholder", PPO, _set(["constants", "ARCHIVE"], "s3://{outputs.bucket}/x"), "placeholders",
     "whole value"),
    ("run placeholder in a constant", PPO, _set(["constants", "RUN"], "{run.id}"), "placeholders", "run-time placeholder"),
    ("unknown placeholder", PPO, _set(["constants", "THING"], "{foo.bar}"), "placeholders", "not a deploy-time"),
    ("account id", PPO, _set(["constants", "OWNER"], "111122223333"), "constants", "AWS account id"),
    ("Region", PPO, _set(["constants", "WHERE"], "us-east-1"), "constants", "AWS Region name"),
    ("ARN", PPO, _set(["constants", "ROLE"], "arn:aws:iam::role/x"), "constants", "an ARN"),
    ("IP address", PPO, _set(["constants", "HOST"], "192.0.2.10"), "constants", "IP address"),
    ("bucket", PPO, _set(["constants", "DATA"], "s3://example-bucket/x"), "constants", "S3 bucket name"),
    ("secret value", PPO, _set(["constants", "NOTE"], "hf_" + "a" * 30), "constants", "looks like a secret"),
    ("secret name", PPO, _set(["constants", "API_PASSWORD"], "x"), "constants", "secret's name"),
    ("group member", N17, _set(["constant_groups", "offline_archives", "members"], ["NOPE"]), "constants", "is not a constant"),
    ("literal archive", N17, _set(["constants", "COSMOS_REASON2_ARCHIVE_S3_URI"], "archive"), "constants",
     "deploy-time placeholder"),
    ("warn_unless reference", N17, _set(["warn_unless", "any_of"], ["secret:nothing"]), "constants", "names no secret"),
    ("rule on an unknown setting", N17, _set(["rules"], [{"rule": "divisible", "setting": "nope", "by": "gpus"}]), "rules",
     "unknown setting"),
    ("divisible by a string", N17, _set(["rules"], [{"rule": "divisible", "setting": "batch_size", "by": "embodiment"}]),
     "rules", "use gpus or an integer setting"),
    ("preset breaks a rule", N17, _set(["presets", "full", "settings", "tune_visual"], True), "rules", "needs 4 GPUs"),
    ("same-bucket on an unknown input", VEL, _set(["rules"], [{"rule": "same-bucket", "input": "nope"}]), "rules",
     "unknown input"),
    ("unknown input kind", VEL, _set(["inputs", "checkpoint", "kinds"], ["policy"]), "inputs", "unknown artifact kind"),
    ("unknown scope", N17, _set(["inputs", "dataset", "scopes"], ["robots"]), "inputs", "unknown read scope"),
    ("input without scopes or kinds", N17, _apply(_delete(["inputs", "dataset", "scopes"]), _delete(["inputs", "dataset", "kinds"])),
     "inputs", "read scopes or artifact kinds"),
    ("require on a missing attribute", VEL, _set(["inputs", "checkpoint", "require"], [{"attribute": "robot", "equals": "g1"}]),
     "inputs", "no attribute 'robot'"),
    ("literal input default", N17, _set(["inputs", "dataset", "default"], "s3://example-bucket/data/"), "inputs",
     "S3 bucket name"),
    ("unknown derive placeholder", DEX, _set(["inputs", "start_pose", "derive"], "{steps.train.outputs}x"), "placeholders",
     "not allowed in derive"),
    ("deploy placeholder in outputs", PPO, _set(["outputs", "env", "WHERE"], "{aws.region}"), "placeholders",
     "not allowed here"),
    ("embedded outputs bucket", PPO, _set(["outputs", "env", "CHECKPOINT_BUCKET"], "s3://{outputs.bucket}"), "outputs",
     "whole value"),
    ("reserved output name", PPO, _set(["outputs", "env", "PAI_OUT"], "{outputs.prefix}"), "env", "reserved"),
    ("absolute artifact glob", PPO, _set(["outputs", "artifacts"], [{"name": "logs", "glob": "/tmp/x"}]), "outputs", "relative"),
    ("unknown artifact kind", PPO, _set(["outputs", "artifacts"], [{"name": "logs", "glob": "x", "kind": "policy"}]), "outputs",
     "unknown artifact kind"),
    ("progress without total", PPO, _set(["outputs", "progress", "log_pattern"], "it (?P<current>[0-9]+)"), "outputs",
     "named groups total"),
    ("result without a group", PPO, _set(["outputs", "metrics", "result"], "reward {score}"), "outputs", "no pattern captures"),
    ("invalid pattern", PPO, _set(["outputs", "metrics", "log_pattern"], "(?P<x>[0-9]"), "outputs", "not a valid regular"),
    ("unknown produced kind", PPO, _set(["produces"], [{"kind": "policy"}]), "produces", "unknown artifact kind"),
    ("undeclared attribute", PPO, _set(["produces"], [{"kind": "rl-checkpoint", "attributes": {"robot": "g1"}}]),
     "produces", "no attribute 'robot'"),
    ("attribute from an unknown setting", PPO, _set(["produces"], [{"kind": "rl-checkpoint",
                                                                     "attributes": {"task": "{settings.nope}"}}]),
     "placeholders", "{settings.<key>} of this entry"),
    ("required secret on EKS", N17, _set(["secrets", "hf_token", "required"], True), "secrets", "rules out an EKS backend"),
    ("secret without _SECRET_ID", N17, _set(["secrets", "hf_token", "env"], "HF_TOKEN"), "schema", "does not match"),
    ("unknown next entry", PPO, _set(["next"], [{"entry": "arena-g1-eval", "input": "checkpoint"}]), "next", "unknown entry"),
    ("next input of another kind", PPO, _set(["next"], [{"entry": DEX, "input": "checkpoint"}]), "next", "accepts none"),
    ("environment budget", COSMOS, _set(["settings", "negative"], {"env": "NEGATIVE", "type": "string", "max_length": 2048}),
     "budget", "above 4096"),
    ("non-ASCII in the entry", PPO, _set(["settings", "task", "default"], "Isaac-Velocity-Fl\u00e4t-G1-v0"), "canonical",
     "non-ASCII"),
    ("control character in a constant", PPO, _set(["constants", "ODD"], "a\u0007b"), "canonical", "control character"),
]


@pytest.mark.parametrize("label, entry_id, edit, rule, fragment", RULE_CASES, ids=[c[0] for c in RULE_CASES])
def test_each_validation_rule_refuses_what_breaks_it(tmp_path, label, entry_id, edit, rule, fragment):
    result = compile_dir(make_catalog(tmp_path, {entry_id: edit}))
    assert_refused(result, rule, fragment)
    finding = next(f for f in result.errors if f.rule == rule and fragment in f.message)
    assert finding.source.endswith(f"entries/{entry_id}.yaml"), finding


def test_findings_name_the_line_in_the_yaml_source(tmp_path):
    directory = make_catalog(tmp_path)
    path = directory / "entries" / "isaac-lab-ppo.yaml"
    path.write_text(path.read_text().replace("  PRIVACY_CONSENT: \"Y\"\n", "  PRIVACY_CONSENT: \"Y\"\n  OWNER: \"111122223333\"\n"))
    result = compile_dir(directory)
    finding = next(f for f in result.errors if f.rule == "constants")
    line = path.read_text().splitlines().index('  OWNER: "111122223333"') + 1
    assert finding.line == line and finding.pointer == "/constants/OWNER" and "111122223333" not in finding.message
    assert finding.text().startswith("catalog/entries/isaac-lab-ppo.yaml:")


def test_a_secret_value_is_never_quoted_in_a_finding(tmp_path):
    secret = "hf_" + "Q" * 36
    result = compile_dir(make_catalog(tmp_path, {PPO: _set(["constants", "NOTE"], secret)}))
    assert result.errors and all(secret not in f.text() for f in result.findings)


def test_catalog_level_rules(tmp_path):
    latest = compile_dir(make_catalog(tmp_path / "a", catalog_edit=lambda c: c["images"]["isaac-lab"].update(tag="latest")))
    assert_refused(latest, "schema", "does not match")
    unanchored = compile_dir(make_catalog(tmp_path / "b", catalog_edit=lambda c: c["images"]["cosmos3-job"].update(
        tag_pattern="nano-.*")))
    assert_refused(unanchored, "schema", "does not match")
    literal = compile_dir(make_catalog(tmp_path / "c", catalog_edit=lambda c: c["scopes"]["datasets"].update(
        bucket="example-datasets-bucket")))
    assert_refused(literal, "scopes", "deploy-time placeholder")
    embedded = compile_dir(make_catalog(tmp_path / "d", catalog_edit=lambda c: c["images"]["isaac-lab"].update(
        repository="team/{project}")))
    assert_refused(embedded, "schema", "does not match")


def test_imports_are_checked(tmp_path):
    outside = compile_dir(make_catalog(tmp_path / "a", {"arena-smoke": _set(["entrypoint", "cmd_from"], "../x.json#/a")}))
    assert_refused(outside, "imports", "inside the checkout")
    missing = compile_dir(make_catalog(tmp_path / "b", {"arena-smoke": _set(["entrypoint", "cmd_from"], "no/such.json#/a")}))
    assert_refused(missing, "imports", "does not exist")
    not_a_list = compile_dir(make_catalog(tmp_path / "c", {"arena-smoke": _set(
        ["entrypoint", "cmd_from"], "isaac-lab-arena-on-aws/arena-test/arena-smoke-a-jobdef.json#/jobDefinitionName")}))
    assert_refused(not_a_list, "imports", "list of strings")
    clash = compile_dir(make_catalog(tmp_path / "d", {"arena-smoke": _set(["constants", "ACCEPT_EULA"], "Y")}))
    assert_refused(clash, "imports", "both imported and set")


# --------------------------------------------------------------------------------------------- layout and extends

def test_layout_problems_are_findings(tmp_path):
    directory = make_catalog(tmp_path)
    (directory / "entries" / "nested").mkdir()
    (directory / "entries" / "nested" / "x.yaml").write_text("a: 1\n")
    (directory / "stray.yaml").write_text("a: 1\n")
    (directory / "pipelines" / "p.yml").write_text("a: 1\n")
    renamed = json.loads(json.dumps(source(PPO)))
    renamed["id"] = "isaac-lab-other"
    (directory / "entries" / "isaac-lab-copy.yaml").write_text(json.dumps(renamed))
    wrong_kind = json.loads(json.dumps(source(CHECK)))
    wrong_kind["kind"] = "Pipeline"
    (directory / "entries" / "gpu-check.yaml").write_text(json.dumps(wrong_kind))
    result = compile_dir(directory)
    messages = rules_of(result)
    assert ("layout", "unexpected catalog source: entries go in entries/<id>.yaml, pipelines in pipelines/<id>.yaml") \
        in messages
    assert any(r == "layout" and ".yaml extension" in m for r, m in messages)
    assert any(r == "ids" and "the file name must be the id" in m for r, m in messages)
    assert any(r == "layout" and "kind must be Workload" in m for r, m in messages)
    assert not any("gpu-check-gr00t" in m and "unknown entry" in m for _, m in messages), "no cascade from a broken parent"


@pytest.mark.parametrize("entries, fragment", [
    ({"a-one": child("a-one", "a-two"), "a-two": child("a-two", "a-one")}, "cycle"),
    ({"a-one": child("a-one", "a-two"), "a-two": child("a-two", "a-three"), "a-three": child("a-three", CHECK)}, "at most 2"),
    ({"a-one": child("a-one", "no-such-entry")}, "unknown entry 'no-such-entry'"),
])
def test_extends_refuses_cycles_depth_and_unknown_parents(tmp_path, entries, fragment):
    result = compile_dir(make_catalog(tmp_path, add=entries))
    assert_refused(result, "extends", fragment)


def test_an_extends_child_sets_its_own_id_version_and_title(tmp_path):
    data = child("gpu-check-copy", CHECK)
    del data["title"]
    result = compile_dir(make_catalog(tmp_path, add={"gpu-check-copy": data}))
    assert not result.ok and any("title" in m for _, m in rules_of(result))


def test_pipeline_and_entry_ids_are_distinct(tmp_path):
    data = yamlstrict.load_file(CATALOG / "pipelines" / "g1-velocity-train-eval.yaml")[0]
    data["id"] = CHECK
    directory = make_catalog(tmp_path)
    (directory / "pipelines" / f"{CHECK}.yaml").write_text(json.dumps(data))
    assert_refused(compile_dir(directory), "ids", "distinct ids")


# --------------------------------------------------------------------------------------------------- overlays

def test_the_example_overlay_compiles_into_the_golden_effective_lock(built):
    result = compiler.compile_catalog(overlays=[OVERLAY], root=REPO)
    assert result.ok and result.findings == []
    lock = result.lock
    assert lock["base"] == {"catalog_digest": built.lock["catalog_digest"], "requires_base_digest": None}
    assert lock["disabled"] == ["gr00t-n17-finetune-4gpu"] and "gr00t-n17-finetune-4gpu" not in lock["entries"]
    assert lock["entries"]["isaac-lab-ppo-anymal"]["origin"] == "overlay"
    assert lock["kinds"]["rl-checkpoint"]["producers"] == ["isaac-lab-ppo", "isaac-lab-ppo-anymal"]
    assert lock["scopes"]["team-datasets"] == {"bucket": "{adoption.team_datasets_bucket}", "prefix": "robots/"}
    assert lock["images"]["gr00t-training-n16"]["repository"] == "{project}/groot-training"
    for entry_id in built.lock["entries"]:
        if entry_id in lock["entries"]:
            assert lock["entries"][entry_id]["digest"] == built.lock["entries"][entry_id]["digest"]
    golden("overlay.lock.json", compiler.comparable(lock))


def test_overlays_cannot_redefine_built_ins_or_disable_unknown_ones(tmp_path):
    data = json.loads(json.dumps(source(CHECK)))
    collision = make_overlay(tmp_path / "a", entries={CHECK: data})
    assert_refused(compiler.compile_catalog(overlays=[collision], root=REPO), "ids", "derive a new id with extends")
    unknown = make_overlay(tmp_path / "b", {"disable": ["no-such-entry"]})
    assert_refused(compiler.compile_catalog(overlays=[unknown], root=REPO), "overlays", "not a built-in")


def test_requires_base_digest_pins_the_built_in_catalog(tmp_path, built):
    other = make_overlay(tmp_path / "a", {"requires_base_digest": DIGEST_A})
    assert_refused(compiler.compile_catalog(overlays=[other], root=REPO), "overlays", "requires the built-in catalog")
    same = make_overlay(tmp_path / "b", {"requires_base_digest": built.lock["catalog_digest"]})
    result = compiler.compile_catalog(overlays=[same], root=REPO)
    assert result.ok and result.lock["base"]["requires_base_digest"] == built.lock["catalog_digest"]


def test_disabling_an_entry_drops_the_built_in_pipelines_that_use_it(tmp_path):
    overlay = make_overlay(tmp_path / "a", {"disable": [DEX]})
    result = compiler.compile_catalog(overlays=[overlay], root=REPO)
    assert result.ok and "gr00t-n17-g1-train-eval" not in result.lock["pipelines"]
    pipeline = yamlstrict.load_file(CATALOG / "pipelines" / "gr00t-n17-g1-train-eval.yaml")[0]
    pipeline["id"] = "team-train-eval"
    own = make_overlay(tmp_path / "b", {"disable": [DEX]}, pipelines={"team-train-eval": pipeline})
    assert_refused(compiler.compile_catalog(overlays=[own], root=REPO), "pipelines", "disabled entries")


def test_every_overlay_problem_is_reported_in_one_run(tmp_path, built):
    bad_entry = child("team-check", CHECK, resources={"gpus": 0})
    broken = make_overlay(tmp_path / "a", {"requires_base_digest": DIGEST_A}, entries={"team-check": bad_entry})
    (broken / "entries" / "team-other.yaml").write_text("id: team-other\nenabled: yes\n")
    second = make_overlay(tmp_path / "b", {"requires_base_digest": built.lock["catalog_digest"]}, name="team-two")
    result = compiler.compile_catalog(overlays=[broken, second], root=REPO)
    rules = rules_of(result)
    assert ("yaml", "'yes' is a YAML 1.1 boolean: write true or false, or quote it if a string is meant") in rules
    assert any(r == "resources" and "at least one GPU" in m for r, m in rules)
    pins = [f for f in result.errors if f.rule == "overlays"]
    assert len(pins) == 1 and pins[0].source == "team-catalog/overlay.yaml" and pins[0].line == 1  # not team-two


def test_an_entrypoint_override_implies_the_run_contract(tmp_path):
    def edit(data):
        data["entrypoint"]["entrypoint"] = ["/bin/sh", "-c"]
        data["image"]["requires_contract"] = False
    result = compile_dir(make_catalog(tmp_path, {CHECK: edit}))
    assert result.ok and result.lock["entries"][CHECK]["compiled"]["image"]["requires_contract"] is True
    assert result.lock["entries"][CHECK]["compiled"]["derived"]["contract"]["entrypoint"] == ["/bin/sh", "-c"]


def test_an_overlay_image_and_scope_replace_the_built_in_ones(tmp_path):
    overlay = make_overlay(tmp_path, {"scopes": {"datasets": {"bucket": "{adoption.team_bucket}", "prefix": "data/"}}})
    result = compiler.compile_catalog(overlays=[overlay], root=REPO)
    assert result.ok and result.lock["scopes"]["datasets"] == {"bucket": "{adoption.team_bucket}", "prefix": "data/"}
    assert result.lock["base"]["catalog_digest"] != result.lock["catalog_digest"]


# --------------------------------------------------------------------------------------------------- versions

def test_a_changed_entry_needs_a_higher_version(tmp_path, built):
    changed = make_catalog(tmp_path / "a", {PPO: lambda d: d["settings"]["num_envs"].update(default=2048)})
    stale = compile_dir(changed, previous=built.lock)
    assert_refused(stale, "version", "raise it to 2")
    bumped = make_catalog(tmp_path / "b", {PPO: _apply(lambda d: d["settings"]["num_envs"].update(default=2048),
                                                       _set(["version"], 2))})
    assert compile_dir(bumped, previous=built.lock).ok
    lowered = copy.deepcopy(built.lock)
    lowered["entries"][PPO]["version"] = 3
    assert_refused(compile_dir(make_catalog(tmp_path / "c"), previous=lowered), "version", "lower than")
    docs_only = make_catalog(tmp_path / "d", {PPO: _set(["summary"], "Another summary of the PPO training entry.")})
    assert compile_dir(docs_only, previous=built.lock).ok


def test_compile_check_and_validate_from_the_command_line(tmp_path, capsys, monkeypatch):
    out = tmp_path / "catalog.lock.json"
    assert catalog_main(["compile", "--overlay", str(OVERLAY), "--out", str(out)]) == 0
    assert catalog_main(["compile", "--overlay", str(OVERLAY), "--out", str(out), "--check"]) == 0
    data = json.loads(out.read_text())
    data["catalog_digest"] = DIGEST_A
    out.write_text(json.dumps(data))
    assert catalog_main(["compile", "--overlay", str(OVERLAY), "--out", str(out), "--check"]) == 9
    assert catalog_main(["validate", "--overlay", str(OVERLAY), "--json"]) == 0
    broken = make_overlay(tmp_path / "x", {"disable": ["nope"]})
    capsys.readouterr()
    assert catalog_main(["validate", "--overlay", str(broken), "--json"]) == 9
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is False and report["findings"][0]["rule"] == "overlays"


# --------------------------------------------------------------------------------------------------- pipelines

def test_pipelines_compile_with_their_steps_in_order(lock):
    pipeline = lock.pipelines["g1-velocity-train-eval"]
    assert pipeline.order == ["train", "eval"] and pipeline.entries() == [PPO, VEL]
    assert pipeline.steps["eval"]["after"] == ["train"] and pipeline.steps["eval"]["preset"] == "eval"
    assert pipeline.params["iterations"] == {"type": "integer", "min": 1, "max": 100000, "default": 1500, "required": False}
    assert pipeline.raw["docs"]["params"] == {"iterations": "PPO iterations of the training step."}


PIPELINE_CASES = [
    ("cycle", "g1-velocity-train-eval", _set(["steps", "train", "after"], ["eval"]), "cycle"),
    ("unknown entry", "g1-velocity-train-eval", _set(["steps", "train", "entry"], "isaac-lab-sac"), "unknown or disabled"),
    ("unknown step", "g1-velocity-train-eval", _set(["steps", "eval", "after"], ["prepare"]), "unknown step"),
    ("unknown param", "g1-velocity-train-eval", _set(["steps", "train", "set", "max_iterations"], "{params.iters}"),
     "unknown param"),
    ("param of another type", "gr00t-n17-g1-train-eval", _set(["steps", "train", "set", "max_steps"], "{params.dataset}"),
     "does not fit"),
    ("unknown setting", "g1-velocity-train-eval", _set(["steps", "train", "set", "iterations"], 5), "no setting"),
    ("value out of range", "g1-velocity-train-eval", _set(["steps", "train", "set", "num_envs"], 0), "below the minimum"),
    ("unknown preset", "g1-velocity-train-eval", _set(["steps", "train", "preset"], "huge"), "has no preset"),
    ("kind mismatch", "gr00t-n17-g1-train-eval", _set(["steps", "gate", "entry"], VEL), "produces none"),
    ("static require", "gr00t-n17-g1-train-eval", _set(["steps", "train", "set", "embodiment"], "ur3"),
     "requires embodiment=g1_dex3"),
    ("missing required input", "g1-velocity-train-eval", _delete(["steps", "eval", "inputs"]), "needs the input checkpoint"),
    ("above the entry's limit", "g1-velocity-train-eval", _set(["steps", "train", "max_runtime"], "9h"), "above the limit"),
]


@pytest.mark.parametrize("label, pipeline_id, edit, fragment", PIPELINE_CASES, ids=[c[0] for c in PIPELINE_CASES])
def test_pipeline_rules(tmp_path, label, pipeline_id, edit, fragment):
    result = compile_dir(make_catalog(tmp_path, pipelines={pipeline_id: edit}))
    assert not result.ok and any(fragment in m for _, m in rules_of(result)), rules_of(result)


def test_a_steps_input_binding_implies_the_dependency(tmp_path):
    result = compile_dir(make_catalog(tmp_path, pipelines={"g1-velocity-train-eval": _delete(["steps", "eval", "after"])}))
    assert result.ok and result.lock["pipelines"]["g1-velocity-train-eval"]["compiled"]["steps"]["eval"]["after"] == ["train"]


# ------------------------------------------------------------------------------------------------ the search path

def _write_lock(path: Path, data: dict) -> Path:
    path.write_text(json.dumps(data))
    return path


def test_the_lock_search_path(tmp_path):
    team = _write_lock(tmp_path / "team.lock.json", json.loads(LOCK_PATH.read_text()))
    config = {"edh": {"catalog": {"lock": "team.lock.json", "overlays": ["overlay-a", str(tmp_path / "b")],
                                  "required": ["gpu-check"], "skipped": {"gpu-check": {"eks": "no-pool"}}}}}
    settings = catalog.catalog_settings(config, environ={}, config_dir=tmp_path)
    assert settings.lock == team and settings.overlays == (tmp_path / "overlay-a", tmp_path / "b")
    assert settings.required == ("gpu-check",) and settings.skipped == {"gpu-check": {"eks": "no-pool"}}
    assert catalog.find_lock(settings=settings, environ={}) == team
    env = {"PAI_EDH_CATALOG_LOCK": str(LOCK_PATH), "PAI_EDH_CATALOG_OVERLAYS": os.pathsep.join(["x", "y"])}
    assert catalog.find_lock(settings=catalog.catalog_settings(config, environ=env, config_dir=tmp_path),
                             environ=env) == LOCK_PATH
    assert catalog.catalog_settings(config, environ=env, config_dir=tmp_path).overlays == (Path("x"), Path("y"))
    assert catalog.find_lock(settings=catalog.catalog_settings({}, environ={}), environ={}) == LOCK_PATH
    assert catalog.find_lock(tmp_path / "team.lock.json") == team
    missing = catalog.catalog_settings({"edh": {"catalog": {"lock": "gone.json"}}}, environ={}, config_dir=tmp_path)
    with pytest.raises(catalog.LockError) as info:
        catalog.find_lock(settings=missing, environ={})
    assert "does not exist" in info.value.message and "--overlay" in info.value.hint  # never falls back silently
    candidates = catalog.lock_candidates(settings=missing, environ={})
    assert [why for _, why in candidates] == ["edh.catalog.lock in config.json", "the built-in catalog of this checkout"]


def test_the_lock_is_verified_when_it_is_loaded(tmp_path):
    data = json.loads(LOCK_PATH.read_text())
    newer = dict(data, min_cli_version="99.0.0")
    with pytest.raises(catalog.LockError) as info:
        catalog.load_lock(_write_lock(tmp_path / "a.json", newer), cli="0.1.0")
    assert info.value.message == "this catalog needs pai 99.0.0 or later (you have 0.1.0): update your checkout."
    assert info.value.exit_code == 2
    tampered = copy.deepcopy(data)
    tampered["entries"][PPO]["compiled"]["resources"]["gpus"] = 2
    with pytest.raises(catalog.LockError) as info:
        catalog.load_lock(_write_lock(tmp_path / "b.json", tampered))
    assert "does not match its digests (isaac-lab-ppo)" in info.value.message
    retagged = copy.deepcopy(data)
    retagged["images"]["isaac-lab"]["tag"] = "other"
    with pytest.raises(catalog.LockError) as info:
        catalog.load_lock(_write_lock(tmp_path / "c.json", retagged))
    assert "catalog_digest" in info.value.message
    with pytest.raises(catalog.LockError) as info:
        catalog.load_lock(_write_lock(tmp_path / "d.json", dict(data, schema="pai.edh/job-catalog-lock-v2")))
    assert "unknown job catalog lock format" in info.value.message
    (tmp_path / "e.json").write_text("{not json")
    with pytest.raises(catalog.LockError):
        catalog.load_lock(tmp_path / "e.json")
    assert catalog.validate_lock_file(tmp_path / "b.json")


def test_unknown_entries_and_presets_get_a_did_you_mean(lock):
    with pytest.raises(catalog.UnknownEntry) as info:
        lock.entry("isaac-lab-pp")
    assert info.value.message == "unknown catalog entry 'isaac-lab-pp'; did you mean isaac-lab-ppo? List: pai edh catalog"
    assert info.value.exit_code == 2
    with pytest.raises(catalog.UnknownEntry) as info:
        lock.entry("g1-velocity-train-eval")
    assert "is a pipeline" in info.value.hint
    with pytest.raises(catalog.RunRefused) as info:
        catalog.resolve(lock.entry(PPO), preset="huge")
    assert "no preset 'huge'" in info.value.message


# ---------------------------------------------------------------------------------------- presets and resolution

def test_values_come_from_defaults_then_the_preset_then_set_then_flags(lock):
    ppo = lock.entry(PPO)
    result = catalog.resolve(ppo, preset="smoke", sets=["max_iterations=50", "num_envs=128"], flags={"num_envs": 512})
    assert result.values == {"task": "Isaac-Velocity-Flat-G1-v0", "num_envs": 512, "max_iterations": 50, "framework": "rsl_rl"}
    assert result.sources == {"task": "default", "num_envs": "flag", "max_iterations": "set", "framework": "default"}
    assert result.max_runtime_s == 1800 and result.preset == "smoke" and result.missing == []
    full = catalog.resolve(ppo, preset="full")
    assert full.values["num_envs"] == 4096 and full.max_runtime_s == 14400


@pytest.mark.parametrize("spec, text, expected", [
    ({"type": "integer", "min": 1, "max": 9}, "5", 5),
    ({"type": "boolean"}, "yes", True),
    ({"type": "boolean"}, "0", False),
    ({"type": "enum", "choices": ["a", "b"]}, "b", "b"),
    ({"type": "number", "min": "0", "max": "1"}, "0.25", "0.25"),
    ({"type": "duration"}, "2h", "7200s"),
    ({"type": "s3-prefix"}, "s3://example-bucket/data/", "s3://example-bucket/data/"),
    ({"type": "s3-uri"}, "s3://example-bucket/data/a.parquet", "s3://example-bucket/data/a.parquet"),
    ({"type": "sha256"}, "a" * 64, "a" * 64),
    ({"type": "string", "pattern": "^x", "max_length": 3}, "xyz", "xyz"),
])
def test_typed_values_parse_from_the_command_line(spec, text, expected):
    assert values.parse_text(spec, text) == expected


@pytest.mark.parametrize("spec, text, fragment", [
    ({"type": "integer", "min": 1, "max": 9}, "10", "above the maximum"),
    ({"type": "integer"}, "1.5", "not an integer"),
    ({"type": "boolean"}, "maybe", "not true or false"),
    ({"type": "enum", "choices": ["a", "b"]}, "c", "not one of"),
    ({"type": "number", "max": "1"}, "1.5", "above the maximum"),
    ({"type": "number"}, "1,5", "not a decimal"),
    ({"type": "s3-prefix"}, "s3://example-bucket/data", "ends with '/'"),
    ({"type": "s3-uri"}, "s3://example-bucket/data/", "names a prefix"),
    ({"type": "s3-uri"}, "https://example.com/x", "not an S3 URI"),
    ({"type": "sha256"}, "ABC", "64 lowercase"),
    ({"type": "string", "max_length": 3}, "abcd", "at most 3"),
    ({"type": "string"}, "a\x00b", "control character"),
])
def test_typed_values_refuse_bad_input(spec, text, fragment):
    with pytest.raises(ValueError) as info:
        values.parse_text(spec, text)
    assert fragment in str(info.value)


def test_booleans_render_in_their_format():
    assert values.render({"type": "boolean"}, True) == "1"
    assert values.render({"type": "boolean", "format": "truefalse"}, False) == "false"
    assert values.render({"type": "duration"}, "30m") == "1800"


def test_requests_refuse_unknown_settings_secrets_and_rule_violations(lock):
    ppo, n17 = lock.entry(PPO), lock.entry(N17)
    with pytest.raises(catalog.RunRefused) as info:
        catalog.resolve(ppo, sets=["max_iteration=5"])
    assert "did you mean max_iterations?" in info.value.message
    secret = "hf_" + "Z" * 30
    for request in ({"sets": [f"task={secret}"]}, {"flags": {"task": secret}}):
        with pytest.raises(catalog.RunRefused) as info:
            catalog.resolve(ppo, **request)
        assert secret not in info.value.message and "looks like a secret" in info.value.message
    with pytest.raises(catalog.RunRefused) as info:
        catalog.resolve(n17, flags={"tune_visual": True})
    assert info.value.message == "--tune-visual needs 4 GPUs - use gr00t-n17-finetune-4gpu."
    with pytest.raises(catalog.RunRefused) as info:
        catalog.resolve(lock.entry("gr00t-n17-finetune-4gpu"), flags={"batch_size": 6})
    assert info.value.message == "--batch-size must be divisible by the GPU count."
    assert catalog.resolve(lock.entry("gr00t-n17-finetune-4gpu"), flags={"tune_visual": True}).values["tune_visual"] is True


def test_the_runtime_stays_within_the_preset_and_the_limit(lock):
    ppo = lock.entry(PPO)
    assert catalog.check_runtime(ppo, "smoke", "20m") == 1200
    assert catalog.check_runtime(ppo, "smoke", "2h", allow_long=True) == 7200
    for text, allow, fragment in (("2h", False, "add --allow-long"), ("9h", True, "above the limit"),
                                  ("30s", False, "at least 60s"), ("soon", False, "not a duration")):
        with pytest.raises(catalog.RunRefused) as info:
            catalog.check_runtime(ppo, "smoke", text, allow_long=allow)
        assert fragment in info.value.message


def test_required_values_are_listed_or_refused(lock):
    cosmos = lock.entry(COSMOS)
    result = catalog.resolve(cosmos)
    assert result.missing == ["--prompt", "--input-clip"]
    with pytest.raises(catalog.RunRefused) as info:
        catalog.resolve(cosmos, require_complete=True)
    assert info.value.message == "cosmos3-nano-generate needs --prompt, --input-clip"
    deployed = catalog.resolve(lock.entry(N17), input_defaults={"DATASET_S3_URI": "s3://example-datasets-bucket/groot-data/x/"})
    assert deployed.missing == [] and deployed.inputs["dataset"].uri.endswith("groot-data/x/")


def test_uris_are_checked_against_the_read_scopes(lock):
    n17 = lock.entry(N17)
    inside = catalog.resolve(n17, inputs={"dataset": "s3://example-datasets-bucket/groot-data/pick/"}, deploy=DEPLOY, lock=lock)
    assert inside.inputs_env() == [{"name": "DATASET_S3_URI", "value": "s3://example-datasets-bucket/groot-data/pick/"}]
    with pytest.raises(catalog.RunRefused) as info:
        catalog.resolve(n17, inputs={"dataset": "s3://example-datasets-bucket/other/"}, deploy=DEPLOY, lock=lock)
    assert info.value.message == ("--dataset s3://example-datasets-bucket/other/ is outside the read scopes of "
                                  "gr00t-n17-finetune (datasets: s3://example-datasets-bucket/groot-data/). The PAI admin "
                                  "adds a scope (catalog_s3_scopes) and applies.")
    unknown = catalog.resolve(n17, inputs={"dataset": "s3://somewhere/else/"}, lock=lock)
    assert any("cannot check --dataset" in w for w in unknown.warnings)
    with pytest.raises(catalog.RunRefused) as info:
        catalog.resolve(n17, inputs={"dataset": "s3://example-datasets-bucket/groot-data/pick"}, deploy=DEPLOY, lock=lock)
    assert "ends with '/'" in info.value.message
    scoped = dict(DEPLOY, scopes={"datasets": {"bucket": "team-bucket", "prefix": "robots/"}})
    assert catalog.resolve(n17, inputs={"dataset": "s3://team-bucket/robots/a/"}, deploy=scoped, lock=lock).warnings == []


def test_producer_runs_bind_to_their_deterministic_prefix(lock):
    ppo, velocity, dex, n17 = lock.entry(PPO), lock.entry(VEL), lock.entry(DEX), lock.entry(N17)
    run_id = "isaac-lab-ppo-261218-091205-7f3a"
    attributes = catalog.produced_attributes(ppo, catalog.resolve(ppo).values)["rl-checkpoint"]
    assert attributes == {"framework": "rsl_rl", "task": "Isaac-Velocity-Flat-G1-v0"}
    binding = catalog.bind_run(velocity, "checkpoint", ppo, run_id, outputs_bucket=DEPLOY["outputs.bucket"],
                               attributes=attributes)
    result = catalog.resolve(velocity, inputs={"checkpoint": binding}, deploy=DEPLOY, lock=lock)
    assert result.inputs_env() == [{"name": "DATA_BUCKET", "value": "example-checkpoints-bucket"},
                                   {"name": "CHECKPOINT_PREFIX", "value": f"edh-runs/isaac-lab-ppo/{run_id}/"}]
    with pytest.raises(catalog.RunRefused) as info:
        catalog.resolve(velocity, inputs={"checkpoint": f"s3://example-models-bucket/edh-runs/isaac-lab-ppo/{run_id}/"},
                        deploy=DEPLOY, lock=lock)
    assert "Bind a run of isaac-lab-ppo" in info.value.message  # same-bucket input: no kept copies
    with pytest.raises(catalog.RunRefused) as info:
        catalog.bind_run(dex, "checkpoint", ppo, run_id, outputs_bucket="b")
    assert "expects gr00t-checkpoint" in info.value.message
    for state, fragment in (("failed", "only under partial/"), ("running", None)):
        if fragment:
            with pytest.raises(catalog.RunRefused) as info:
                catalog.bind_run(velocity, "checkpoint", ppo, run_id, outputs_bucket="b", state=state)
            assert fragment in info.value.message
        else:
            warnings = []
            catalog.bind_run(velocity, "checkpoint", ppo, run_id, outputs_bucket="b", state=state, warnings=warnings)
            assert "has not finished" in warnings[0]
    with pytest.raises(catalog.RunRefused) as info:
        catalog.bind_run(velocity, "checkpoint", ppo, run_id, outputs_bucket="b", state="running", consumer_backend="eks")
    assert "wait for it, or use a pipeline" in info.value.message
    with pytest.raises(catalog.RunRefused) as info:
        catalog.bind_run(velocity, "checkpoint", ppo, run_id, outputs_bucket="b", producer_backend="local",
                         consumer_backend="batch")
    assert "--local run" in info.value.message
    ur3 = catalog.produced_attributes(n17, catalog.resolve(n17, flags={"embodiment": "ur3"}).values)["gr00t-checkpoint"]
    with pytest.raises(catalog.RunRefused) as info:
        catalog.bind_run(dex, "checkpoint", n17, "gr00t-n17-finetune-261218-101500-a1b2", outputs_bucket="b", attributes=ur3)
    assert info.value.message == ("--checkpoint expects a gr00t-checkpoint with embodiment g1_dex3; run "
                                  "gr00t-n17-finetune-261218-101500-a1b2 has embodiment ur3.")
    warnings = []
    anymal = {"framework": "rsl_rl", "task": "Isaac-Velocity-Flat-Anymal-D-v0"}
    catalog.bind_run(velocity, "checkpoint", ppo, run_id, outputs_bucket="b", attributes=anymal, warnings=warnings)
    assert "task" in warnings[0]
    cosmos = lock.entry(COSMOS)
    with pytest.raises(catalog.RunRefused) as info:   # an s3-uri input takes one object, never a whole run folder
        catalog.bind_run(cosmos, "input_clip", cosmos, "cosmos3-nano-generate-261218-091205-0a1b", outputs_bucket="b")
    assert "takes one object" in info.value.message and "--uri" in info.value.message


def test_derived_inputs_come_from_the_producer_run(lock):
    dex, n17 = lock.entry(DEX), lock.entry(N17)
    g1 = catalog.produced_attributes(n17, catalog.resolve(n17).values)["gr00t-checkpoint"]
    binding = catalog.bind_run(dex, "checkpoint", n17, "gr00t-n17-finetune-261218-101500-a1b2", outputs_bucket="b",
                               attributes=g1, producer_inputs={"dataset": {"uri": "s3://example-datasets-bucket/groot-data/g1/"}})
    result = catalog.resolve(dex, inputs={"checkpoint": binding}, deploy=DEPLOY, lock=lock)
    assert result.inputs["start_pose"].uri == "s3://example-datasets-bucket/groot-data/g1/data/chunk-000/episode_000000.parquet"
    assert result.missing == []


def test_request_environments_of_every_built_in_match_the_golden_file(lock):
    """The exact envVars per backend: run variables first, settings in catalog order, inputs, and in legacy mode the
    rendered output variables."""
    inputs = {N17: {"dataset": "s3://example-datasets-bucket/groot-data/pick/"},
              "gr00t-n17-finetune-4gpu": {"dataset": "s3://example-datasets-bucket/groot-data/pick/"},
              "gr00t-n16-finetune": {"dataset": "s3://example-datasets-bucket/groot-data/ur3/"},
              VEL: {"checkpoint": "s3://example-checkpoints-bucket/edh-runs/isaac-lab-ppo/isaac-lab-ppo-261218-091205-7f3a/"},
              DEX: {"checkpoint": "s3://example-checkpoints-bucket/edh-runs/gr00t-n17-finetune/x/",
                    "start_pose": "s3://example-datasets-bucket/groot-data/pick/data/chunk-000/episode_000000.parquet"},
              COSMOS: {"input_clip": "s3://example-datasets-bucket/groot-data/clip.mp4"}}
    flags = {COSMOS: {"prompt": "A robot arm places a cube in a bin."}}
    report = {}
    for entry_id, entry in sorted(lock.entries.items()):
        run_id = catalog.new_run_id(entry_id, now=NOW, random_hex=lambda: "0a1b")
        resolution = catalog.resolve(entry, inputs=inputs.get(entry_id), flags=flags.get(entry_id), deploy=DEPLOY,
                                     lock=lock, require_complete=True)
        meta = catalog.run_meta(cli="0.1.0", preset=resolution.preset, by="jdoe", submitted="2026-12-18T09:12:05Z")
        layout = catalog.RunLayout(entry_id, run_id, outputs_bucket=DEPLOY["outputs.bucket"])
        forms = {}
        if entry.declares("batch"):
            forms["batch"] = catalog.request_env(resolution, backend="batch", run_id=run_id, meta=meta)
            if not entry.requires_contract:
                forms["batch-legacy"] = catalog.request_env(resolution, backend="batch", run_id=run_id, meta=meta,
                                                            legacy=True, layout=layout)
        if entry.declares("eks"):
            forms["eks"] = catalog.request_env(resolution, backend="eks", run_id=run_id, meta=meta)
        for items in forms.values():
            assert [i["name"] for i in items][:2] == ["PAI_RUN_ID", "PAI_RUN_META"]
            assert len(json.dumps(items, separators=(",", ":"))) <= 4096
        report[entry_id] = {"run_id": run_id, "preset": resolution.preset, "max_runtime_s": resolution.max_runtime_s,
                            "forms": forms}
    golden("requests.json", report)


def test_the_request_environment_budget_and_the_run_metadata(lock):
    cosmos = lock.entry(COSMOS)
    prompt = "x" * 2000
    resolution = catalog.resolve(cosmos, flags={"prompt": prompt}, inputs={"input_clip": "s3://b-bucket/c.mp4"})
    meta = catalog.run_meta(cli="0.1.0", preset="default", label="nightly", by="jdoe", submitted="2026-12-18T09:12:05Z")
    run_id = "cosmos3-nano-generate-261218-091205-0a1b"
    assert len(json.dumps(catalog.request_env(resolution, backend="eks", run_id=run_id, meta=meta))) <= 4096
    with pytest.raises(catalog.RunRefused) as info:
        catalog.request_env(resolution, backend="eks", run_id=run_id, meta=meta,
                            extra=[{"name": "PADDING", "value": "y" * 2000}])
    assert "above 4096" in info.value.message
    with pytest.raises(catalog.RunRefused):
        catalog.run_meta(cli="0.1.0", label="x" * 41)
    with pytest.raises(catalog.RunRefused):
        catalog.run_meta(cli="0.1.0", parents=[f"isaac-lab-ppo-261218-0912{i:02d}-0a1b" for i in range(30)])
    with pytest.raises(catalog.RunRefused) as info:
        catalog.request_env(catalog.resolve(lock.entry(VEL), inputs={"checkpoint": "s3://b-bucket/edh-runs/x/"}),
                            backend="batch", run_id="arena-g1-velocity-eval-261218-091205-0a1b", meta=meta, legacy=True)
    assert "needs the run contract" in info.value.message


def test_extra_environment_variables_follow_the_entry_policy(lock, built):
    ppo = lock.entry(PPO)
    assert catalog.check_extra_env(ppo, []) == []
    with pytest.raises(catalog.RunRefused) as info:
        catalog.check_extra_env(ppo, ["DEBUG=1"])
    assert "does not take --env" in info.value.message
    raw = copy.deepcopy(built.lock["entries"][PPO])
    raw["compiled"]["policy"]["allow_unlisted_env"] = True
    open_entry = catalog.Entry(PPO, raw)
    assert catalog.check_extra_env(open_entry, ["DEBUG=1"]) == [{"name": "DEBUG", "value": "1"}]
    for pair, fragment in (("AWS_PROFILE=x", "reserved"), ("MY_TOKEN=x", "looks like a secret"), ("TASK=x", "setting"),
                           ("lower=x", "upper-case"), ("NOTE=" + "AKIA" + "Q" * 16, "looks like a secret")):
        with pytest.raises(catalog.RunRefused) as info:
            catalog.check_extra_env(open_entry, [pair])
        assert fragment in info.value.message


# ------------------------------------------------------------------------------------------ run ids and the layout

def test_run_ids_are_deterministic_in_shape_and_fit_every_backend():
    longest = "a" * 32
    run_id = catalog.new_run_id(longest, now=NOW, random_hex=lambda: "7f3a")
    assert run_id == f"{longest}-261218-091205-7f3a" and len(run_id) == 51 and names.RUN_ID_RE.match(run_id)
    draws = iter(["0001", "0002"])
    taken = {f"{longest}-261218-091205-0001"}
    assert catalog.new_run_id(longest, now=NOW, taken=taken, random_hex=lambda: next(draws)).endswith("-0002")
    with pytest.raises(catalog.RunRefused):
        catalog.new_run_id(longest, now=NOW, taken=lambda _: True, random_hex=lambda: "0000")
    real = catalog.new_run_id("gpu-check")
    assert re.match(r"^gpu-check-\d{6}-\d{6}-[0-9a-f]{4}$", real)
    assert runs.run_timestamp(run_id) == NOW.replace(microsecond=0)
    assert runs.entry_of("isaac-lab-ppo-anymal-261218-091205-7f3a", ["isaac-lab-ppo", "isaac-lab-ppo-anymal"]) == \
        "isaac-lab-ppo-anymal"


@pytest.mark.parametrize("name, ok", [("jdoe-ppo-01", True), ("a", True), ("x" * 51, True), ("x" * 52, False),
                                      ("Upper", False), ("dots.not", False), ("-start", False), ("end-", False),
                                      ("new\nline", False), ("snake_case", False)])
def test_own_run_names(name, ok):
    if ok:
        assert catalog.check_run_name(name) == name
    else:
        with pytest.raises(catalog.RunRefused):
            catalog.check_run_name(name)


def test_portal_run_ids_and_label_values():
    assert catalog.portal_run_id(PPO, "8C0B5F3E-1D2A-4B6C-9E7F-0A1B2C3D4E5F") == "isaac-lab-ppo-j8c0b5f3e1d2a"
    with pytest.raises(ValueError):
        catalog.portal_run_id(PPO, "not-a-job-id")
    assert catalog.valid_label_value("jdoe") and catalog.valid_label_value("j.doe_1")
    assert not catalog.valid_label_value("-jdoe") and not catalog.valid_label_value("j" * 64) \
        and not catalog.valid_label_value("")


def test_the_run_layout():
    layout = catalog.RunLayout(PPO, "isaac-lab-ppo-261218-091205-7f3a", outputs_bucket="out-bucket",
                               records_bucket="rec-bucket", models_bucket="mod-bucket")
    assert layout.prefix == "edh-runs/isaac-lab-ppo/isaac-lab-ppo-261218-091205-7f3a"
    assert layout.uri == "s3://out-bucket/" + layout.prefix and layout.folder_uri == layout.uri + "/"
    assert layout.partial_prefix == layout.prefix + "/partial/" and layout.kept_uri == "s3://mod-bucket/" + layout.prefix + "/"
    assert layout.run_key == "v1/runs/isaac-lab-ppo/isaac-lab-ppo-261218-091205-7f3a/run.json"
    assert layout.status_key.endswith("/status.json") and layout.heartbeat_key.endswith("/heartbeat.json")
    assert layout.log_part_key(2, 7) == "v1/logs/isaac-lab-ppo/isaac-lab-ppo-261218-091205-7f3a/part-2-00007.log"
    assert layout.log_part_key("x7k2p", 1).endswith("part-x7k2p-00001.log")
    with pytest.raises(ValueError):
        layout.log_part_key("../a", 1)
    created = datetime(2026, 12, 31, 23, 59, tzinfo=timezone.utc)
    assert layout.index_key(created) == "v1/index/2026-12/isaac-lab-ppo/isaac-lab-ppo-261218-091205-7f3a.json"
    assert layout.records_uri == "s3://rec-bucket/v1/runs/isaac-lab-ppo/isaac-lab-ppo-261218-091205-7f3a/"
    assert layout.render("{outputs.prefix}/results") == layout.prefix + "/results"
    assert layout.render("{outputs.uri}") == layout.uri
    assert layout.outputs_env({"CHECKPOINT_PREFIX": "{outputs.prefix}", "CHECKPOINT_BUCKET": "{outputs.bucket}"}) == [
        {"name": "CHECKPOINT_BUCKET", "value": "out-bucket"}, {"name": "CHECKPOINT_PREFIX", "value": layout.prefix}]
    with pytest.raises(ValueError):
        catalog.RunLayout(PPO, layout.run_id).render("{outputs.bucket}")
    assert layout.local_dir("~/pai-runs") == Path("~/pai-runs").expanduser() / layout.run_id
    assert layout.local_record("/state") == Path("/state/runs") / f"{layout.run_id}.json"
    assert catalog.outputs_expire_on(created) == "2027-01-14"
    with pytest.raises(ValueError):
        catalog.RunLayout("Bad_Id", layout.run_id)


# ------------------------------------------------------------------------------------------------------ readiness

def definition(entry, *, revision=4, marker=None, contract="v1", digest_image=True, queue="pai-dev-isaac-lab",
               timeout=1800):
    env = [{"name": "PAI_CATALOG", "value": marker or entry.marker}, {"name": "TASK", "value": "x"}]
    if contract == "v1":
        env.append({"name": "PAI_RUN_CONTRACT", "value": "{}"})
    image = "111122223333.dkr.ecr.eu-west-1.amazonaws.com/physical-ai/isaac-lab" + ("@sha256:" + "a" * 64 if digest_image
                                                                                   else ":3.0.0-beta2-g1")
    return {"jobDefinitionName": f"pai-dev-{entry.id}",
            "jobDefinitionArn": f"arn:aws:batch:eu-west-1:111122223333:job-definition/pai-dev-{entry.id}:{revision}",
            "revision": revision, "status": "ACTIVE", "type": "container",
            "containerProperties": {"image": image, "environment": env},
            "timeout": {"attemptDurationSeconds": timeout} if timeout else {},
            "tags": {"pai:workload": entry.id, "pai:protected": "true", "pai:queue": queue,
                     "pai:instance-type": "g6e.4xlarge"}}


QUEUES = [{"jobQueueName": "pai-dev-isaac-lab", "jobQueueArn": "arn:aws:batch:eu-west-1:111122223333:job-queue/pai-dev-isaac-lab",
           "state": "ENABLED", "status": "VALID"},
          {"jobQueueName": "pai-dev-gr00t", "state": "DISABLED", "status": "VALID"}]


def test_readiness_of_a_typical_deployment_matches_the_golden_matrix(lock):
    """Isaac Lab entries deployed on Batch (one drifted, one without the run contract), the GR00T queue switched off,
    an EKS cluster with two profiles, and a desktop with one 24 GiB GPU."""
    entries = lock.entries
    definitions = [definition(entries["gpu-check"]), definition(entries[PPO], contract="none"),
                   definition(entries["arena-smoke"], contract="none"),
                   definition(entries[VEL], marker="v1/1/000000000000"),
                   definition(entries[N17], queue="pai-dev-gr00t"),
                   definition(entries["gpu-check-gr00t"], contract="none", queue="pai-dev-gr00t")]
    eks = {"clusters": {"pai-cosmos": {"namespace": "edh-jobs",
                                       "profiles": {"gpu-check": {"catalog_digest": entries["gpu-check"].marker},
                                                    "cosmos3-nano-generate": {"catalog_digest": DIGEST_A}}},
                        "pai-other": {"profiles": ["isaac-lab-ppo"], "quota_gpus": 0}}}
    matrix = catalog.readiness_matrix(lock, definitions=definitions, queues=QUEUES, clusters=["pai-cosmos", "pai-other", "osmo"],
                               eks_config=eks, local=catalog.LocalProbe(runtime="podman", gpus=1, gpu_memory_gib=24),
                               skipped={"gr00t-n16-finetune": {"batch": "off"}})
    states = {eid: {b: r.state for b, r in per.items()} for eid, per in matrix.items()}
    assert states["gpu-check"] == {"batch": "ready", "eks": "ready", "local": "ready"}
    assert states[PPO]["batch"] == "ready (legacy)" and states[PPO]["eks"] == "disabled"
    assert states[VEL] == {"batch": "ready (drift)", "eks": "not-deployed", "local": "-"}
    assert states[N17]["batch"] == "disabled" and states[N17]["local"] == "needs-gpu"
    assert states["gpu-check-gr00t"]["batch"] == "not-deployed"            # needs the contract, deployed without it
    assert states["gr00t-n16-finetune"]["batch"] == "not-deployed" and states["arena-g1-dex3-eval"]["batch"] == "not-deployed"
    assert states[COSMOS] == {"batch": "-", "eks": "ready (drift)", "local": "needs-gpu"}
    golden("readiness.json", {eid: {b: r.as_dict() for b, r in per.items()} for eid, per in matrix.items()})


def test_batch_readiness_states(lock):
    ppo = lock.entry(PPO)
    assert rd.batch_readiness(ppo, [], QUEUES).fix.startswith("isaac-lab-ppo has no visible definition. The PAI admin")
    skipped = rd.batch_readiness(ppo, [], QUEUES, {PPO: {"batch": "needs-image"}})
    assert skipped.reason == "needs-image" and "pai edh admin catalog images" in skipped.fix
    assert rd.batch_readiness(ppo, [definition(ppo, queue="pai-dev-elsewhere")], QUEUES).state == "not-visible"
    assert rd.batch_readiness(ppo, [definition(ppo, digest_image=False)], QUEUES).detail == "its image is not pinned by digest"
    assert rd.batch_readiness(ppo, [definition(ppo, timeout=None)], QUEUES).state == "not-deployed"
    newest = rd.batch_readiness(ppo, [definition(ppo, revision=3, marker="v1/0/000000000000"), definition(ppo, revision=5)],
                                QUEUES)
    assert newest.state == "ready" and newest.data["revision"] == 5 and newest.detail == "pai-dev-isaac-lab-ppo:5 on pai-dev-isaac-lab"
    unprotected = definition(ppo)
    unprotected["tags"]["pai:protected"] = "false"
    assert rd.batch_readiness(ppo, [unprotected], QUEUES).state == "not-deployed"
    denied = rd.batch_readiness(ppo, catalog.Unavailable("not-allowed", "HTTP 400"), QUEUES)
    assert denied.state == "not-allowed" and "pai edh login" in denied.fix
    assert rd.batch_readiness(ppo, [definition(ppo)], catalog.Unavailable("unreachable")).state == "unreachable"
    assert rd.batch_readiness(lock.entry(COSMOS), [], QUEUES).state == "-"
    assert rd.batch_readiness(ppo, None, None).state == "unknown"


def test_eks_and_local_readiness_states(lock):
    check, cosmos, velocity = lock.entry("gpu-check"), lock.entry(COSMOS), lock.entry(VEL)
    assert rd.eks_readiness(check, ["c1"], None).reason == "no-eks"
    config = {"clusters": {"c1": {"profiles": {"gpu-check": {}}}, "c2": {"profiles": {}}}}
    assert rd.eks_readiness(check, ["c1"], config).state == "ready"
    no_profile = rd.eks_readiness(check, ["c2"], config)
    assert no_profile.state == "not-deployed" and no_profile.reason == "no-profile"
    assert rd.eks_readiness(check, ["c1", "c2"], config, cluster="c2").state == "not-deployed"
    assert rd.eks_readiness(check, [], config).detail == "no configured cluster is visible to this EDH cluster"
    assert rd.eks_readiness(check, catalog.Unavailable("not-allowed"), config).fix.endswith("run pai edh login")
    assert rd.eks_readiness(check, None, config).state == "ready"   # token-only users: from the team configuration
    assert rd.eks_readiness(cosmos, [{"name": "c1"}], {"clusters": {"c1": {"profiles": {COSMOS: {
        "catalogDigest": cosmos.digest[7:19]}}}}}).state == "ready"
    assert rd.local_readiness(velocity, catalog.LocalProbe("podman", 1, 48)).reason == "unsupported"
    assert rd.local_readiness(check, catalog.LocalProbe(None, 1, 48)).state == "needs-runtime"
    assert rd.local_readiness(check, catalog.LocalProbe("docker", 0, None)).state == "needs-gpu"
    small = rd.local_readiness(lock.entry(N17), catalog.LocalProbe("podman", 1, 24))
    assert small.fix == "gr00t-n17-finetune needs at least 32 GiB of GPU memory; this machine has 24 GiB."
    assert rd.local_readiness(check, None).state == "unknown"
    assert rd.local_readiness(lock.entry("gr00t-n17-finetune-4gpu"), catalog.LocalProbe("podman", 8, 80)).state == "-"


def test_choosing_a_backend(lock):
    ppo, check = lock.entry(PPO), lock.entry("gpu-check")
    ready = rd.Readiness("batch", "ready", "pai-dev-isaac-lab-ppo:4 on pai-dev-isaac-lab")
    states = {"batch": ready, "eks": rd.Readiness("eks", "not-deployed", "no profile"), "local": rd.Readiness("local", "ready")}
    choice = catalog.choose_backend(ppo, states)
    assert choice.backend == "batch" and choice.line == ("backend batch: pai-dev-isaac-lab-ppo:4 on pai-dev-isaac-lab "
                                                         "(eks: not deployed)")
    eks_first = {"batch": rd.Readiness("batch", "not-deployed", "no visible definition", fix="deploy it"),
                 "eks": rd.Readiness("eks", "ready", "c1"), "local": rd.Readiness("local", "-")}
    assert catalog.choose_backend(ppo, eks_first).backend == "eks"
    with pytest.raises(catalog.NotReady) as info:
        catalog.choose_backend(ppo, eks_first, "batch")
    assert info.value.exit_code == 4 and info.value.hint == "deploy it"
    with pytest.raises(catalog.NotReady) as info:
        catalog.choose_backend(ppo, eks_first, force_batch=True)
    assert "batch: no visible definition" in info.value.message
    nothing = {"batch": rd.Readiness("batch", "not-deployed", "no visible definition", fix="the PAI admin deploys it"),
               "eks": rd.Readiness("eks", "not-deployed", "no EKS front door"), "local": rd.Readiness("local", "ready")}
    others = {"gpu-check": {"batch": ready}, "arena-smoke": {"batch": ready}}
    with pytest.raises(catalog.NotReady) as info:
        catalog.choose_backend(lock.entry(VEL), nothing, lock=lock, all_states={**others, VEL: nothing})
    assert "run it now on this machine: --local" in info.value.hint
    with pytest.raises(catalog.NotReady) as info:
        catalog.choose_backend(check, nothing, lock=lock, all_states={**others, "gpu-check": nothing})
    assert "did you mean arena-smoke (ready on batch)?" in info.value.hint
    drift = {"batch": rd.Readiness("batch", "ready (drift)", "x", data={"deployed": "v1/1/000000000000"})}
    assert catalog.choose_backend(ppo, drift).backend == "batch"
    with pytest.raises(catalog.Conflict) as info:
        catalog.choose_backend(ppo, drift, require_current=True)
    assert info.value.exit_code == 8 and "drop --require-current" in info.value.message
    assert catalog.choose_backend(ppo, states, "local").backend == "local"


def test_the_listing_cache_keeps_projected_listings_for_a_minute(tmp_path, lock):
    clock = [1000.0]
    cache = catalog.ListingCache(tmp_path / "state", clock=lambda: clock[0])
    calls = []

    def load():
        calls.append(1)
        return [definition(lock.entry(PPO))]

    first = cache.fetch("definitions", "edh-test1/jdoe", load)
    assert cache.fetch("definitions", "edh-test1/jdoe", load) == first and len(calls) == 1
    assert set(first[0]) == set(rd.project_definition(definition(lock.entry(PPO))))
    stored = (tmp_path / "state" / "catalog-listings.json").read_text()
    assert '"TASK"' not in stored and "PAI_RUN_CONTRACT" not in stored
    assert stat.S_IMODE((tmp_path / "state" / "catalog-listings.json").stat().st_mode) == 0o600
    assert cache.get("definitions", "edh-other/jdoe") is None
    clock[0] += 61
    cache.fetch("definitions", "edh-test1/jdoe", load)
    assert len(calls) == 2
    assert cache.fetch("clusters", "s", lambda: catalog.Unavailable("unreachable")).state == "unreachable"
    assert cache.get("clusters", "s") is None
    assert rd.batch_readiness(lock.entry(PPO), first, QUEUES).state == "ready"


# ------------------------------------------------------------------------------------------------ the run path

def test_the_run_path_needs_neither_pyyaml_nor_the_compiler():
    code = ("import sys, pai.edh.catalog as c; c.load_lock(); c.resolve(c.load_lock().entry('gpu-check'));"
            "print(sorted(m for m in ('yaml', 'pai.edh.catalog.compiler') if m in sys.modules))")
    answer = subprocess.run([os.sys.executable, "-c", code], cwd=REPO, capture_output=True, text=True, timeout=60,
                            env={k: v for k, v in os.environ.items() if not k.startswith("PAI_EDH_")})
    assert answer.returncode == 0, answer.stderr
    assert answer.stdout.strip() == "[]"
