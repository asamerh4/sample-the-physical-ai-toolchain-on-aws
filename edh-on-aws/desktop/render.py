#!/usr/bin/env python3
"""Render the PAI desktop SSM Command documents (schema 2.2) from the sources in this folder.

Usage (standard library only; run it with ``python3 -I`` from any directory):

    python3 -I edh-on-aws/desktop/render.py --site SITE.json   # documents for one EDH cluster
    python3 -I edh-on-aws/desktop/render.py --example          # neutral placeholders (CI and review)
    python3 -I edh-on-aws/desktop/render.py --example --check  # every check, nothing written

Output (``--out``, default ``edh-on-aws/desktop/build/``, git-ignored):

- ``documents/<key>.json``: the content of each SSM Command document exactly as it is sent to SSM;
- ``manifest.json``: release, document names, revisions, parameters, steps and sizes;
- ``review/<key>/<step>.sh``: every rendered step script, and ``review/runtime.sh``, for reading and testing.

How a document is built (``catalog.json`` lists the documents and their steps):

- The **runtime library** (key ``runtime``) holds the shared code: the prelude (``prelude-core.sh``,
  ``prelude-log.sh``) and the Python helper (``lib/*.py``). It is a Command document whose only step is
  ``exit 0``; nobody sends it. The first step of the setup, add-on and image-prepare documents reads it with the
  desktop's instance role (``ssm:GetDocument``), checks its SHA-256 against the value pinned in that step, and only
  then uses it; it installs it under ``/var/lib/pai-desktop/lib/`` (named by the hash of its full content) for the
  later steps. This keeps every document plain text and below SSM's size limit.
- A small **block per document** (identity, parameter rules, expected revisions, egress hosts, the site values the
  target checks need) is written into that document. One-step documents (status, cancel, logs,
  image-generalize) carry the block and the parts of the runtime they need inline.
- Each **step** is ``#!/bin/bash``, read-only identity lines, ``readonly PIN_<KEY>='<value>'`` for the
  ``versions.env`` keys it uses, ``SITE_<KEY>`` lines for the site values it uses, the runtime loader, and its body.

Revisions (``sha16`` is the first 16 hex digits of SHA-256; ``strip`` drops full-line comments and runs of blank
lines and keeps ``#!`` and ``#%`` lines)::

    PRELUDE_REV = sha16(strip(prelude-core.sh) + strip(lib/core.py))
    STEP_REV    = sha16(PRELUDE_REV + pins + content site values + strip(body))
    DOC_REV     = sha16(sorted step revisions + parameter schema + release + revision of the runtime sources)

Logging code (``prelude-log.sh``), comments and location-only site values never change a stage revision, so they
never re-run a stage; the pai CLI repository, commit and source archive (location and digest) and the Isaac Lab
image do.

Checks (every document, every run): at most 61,440 bytes of content (the CI gate) and at most 65,536 bytes even if
a JSON encoder later escapes ``<``, ``>`` and ``&`` as six-byte sequences (SSM's limit); no ``{{`` (parameters
reach the scripts only as ``SSM_<Name>`` environment variables, never by substitution), no ``@@``, no xtrace;
anchored, RE2-compatible parameter patterns whose defaults match; ``finallyStep`` only on the last step; ASCII only;
valid document names.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import copy
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
SITE_SCHEMA = "pai.edh.desktop-site/1"
CATALOG_SCHEMA = "pai.edh.desktop-catalog/1"
MANIFEST_SCHEMA = "pai.edh.desktop-documents/1"
SIZE_LIMIT = 61440            # the CI gate: 60 KiB of document content, as sent to SSM
SSM_LIMIT = 65536             # SSM's limit, also after a re-encoding that escapes < > & as \u003c \u003e \u0026
LIB_DIR = "/var/lib/pai-desktop/lib"
LIBRARY_KEY = "runtime"
BLOCK_DELIM = "PAI_BLOCK_EOF"
HELPER_DELIM = "PAI_PY_EOF"
EMBED_DELIM = "PAI_EMBED_EOF"
EMBED_RE = re.compile(r"^image/[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
STEP_NAME_RE = re.compile(r"^(s[0-9]{2}-[a-z0-9]+(-[a-z0-9]+)*|[a-z]{3,12})$")
# Run Command accepts only letters, digits and underscores in a step name: step s20-base is plugin s20_base.
SSM_STEP_NAME_RE = re.compile(r"^[A-Za-z0-9_]{1,64}$")


def ssm_step_name(name: str) -> str:
    """The name of a PAI step inside the SSM document (and in Run Command's plugin list)."""
    plugin = name.replace("-", "_")
    if not SSM_STEP_NAME_RE.match(plugin):
        raise RenderError(f"step {name}: not a valid Run Command step name")
    return plugin
KEY_RE = re.compile(r"^[a-z][a-z0-9-]{1,40}$")
DOC_NAME_RE = re.compile(r"^[a-zA-Z0-9_.-]{3,128}$")
KINDS = ("always", "revision", "addon", "finally", "op")
TARGETS = ("desktop", "desktop-or-builder", "builder", "builder-or-bake-desktop", "bake-desktop")
TIMEOUT_BOUNDS = (30, 14400)
PRELUDE_CORE = "prelude-core.sh"
PRELUDE_LOG = "prelude-log.sh"
HELPER_CORE = "lib/core.py"
HELPER_PARTS = {"setup": "lib/setup.py", "status": "lib/status.py", "ops": "lib/ops.py"}
HELPER_MAIN = "lib/main.py"
XTRACE_RE = re.compile(r"^\s*set\s+(-[A-Za-z]*x|-o\s+xtrace\b)|BASH_XTRACEFD", re.M)
RE2_UNSAFE = re.compile(r"\(\?[=!<]|\\[1-9]|\(\?P=|\\[bBAZz]|[*+?}]\+|\(\?>")

# versions.env: the value class of a key comes from its suffix.
VALUE_CLASSES = (
    ("_REPOSITORY", r"^https://[A-Za-z0-9.-]+(/[A-Za-z0-9._-]+)+$"),
    ("_URL", r"^https://[A-Za-z0-9.-]+(/[A-Za-z0-9._~%+-]+)+/?$"),
    ("_REPO", r"^https://[A-Za-z0-9.-]+(/[A-Za-z0-9._~%+-]+)+$"),
    ("_SHA256", r"^[0-9a-f]{64}$"),
    ("_COMMIT", r"^[0-9a-f]{40}$"),
    ("_FINGERPRINT", r"^[0-9A-F]{40}$"),
    ("_PACKAGES", r"^[a-z0-9][a-z0-9.+-]+( [a-z0-9][a-z0-9.+-]+)*$"),
    ("_EXTRAS", r"^[a-z0-9][a-z0-9-]*( [a-z0-9][a-z0-9-]*)*$"),
    ("_HOSTS", r"^[a-z0-9][a-z0-9.-]+\.[a-z]{2,}( [a-z0-9][a-z0-9.-]+\.[a-z]{2,})*$"),
    ("_RELEASE", r"^[1-9][0-9]{0,5}$"),
    ("_MAJOR", r"^[1-9][0-9]{2}$"),
    ("_BRANCH", r"^[1-9][0-9]{2}$"),
    ("_GB", r"^[1-9][0-9]{0,4}$"),
    ("_VERSION", r"^[A-Za-z0-9][A-Za-z0-9.:~+-]{0,80}$"),
)

# Site values (the adopter's, per EDH cluster): path in the site file, rule (an ERE-compatible regex, or (min, max)
# for integers), default (None: required), and whether the value changes what a stage installs (then it is part of
# the revision of every step that uses it).
SITE_KEYS = {
    "cluster_id": (("cluster_id",), r"^edh-[A-Za-z0-9]{1,32}$", None, False),
    "document_prefix": (("document_prefix",), r"^[a-zA-Z0-9_.-]{3,100}-$", None, False),
    "settings_parameter": (("settings_parameter",), r"^(/[A-Za-z0-9_.-]{1,128}){2,8}$", None, False),
    "pai_cli_repository": (("pai_cli", "repository"), r"^https://[A-Za-z0-9.-]+(/[A-Za-z0-9._-]+)+$", None, True),
    "pai_cli_commit": (("pai_cli", "commit"), r"^[0-9a-f]{40}$", None, True),
    # A private fork: the source archive of that commit (git archive, made in the team's CI) in S3, and its digest.
    "pai_cli_artifact_s3_uri": (("pai_cli", "artifact_s3_uri"),
                                r"^(s3://[a-z0-9][a-z0-9.-]{1,61}[a-z0-9](/[A-Za-z0-9._-]+){1,40})?$", "", True),
    "pai_cli_artifact_sha256": (("pai_cli", "artifact_sha256"), r"^([0-9a-f]{64})?$", "", True),
    "isaac_lab_image_repository": (("isaac_lab_image", "repository"),
                                   r"^([a-z0-9]+([._-][a-z0-9]+)*(/[a-z0-9]+([._-][a-z0-9]+)*){0,4})?$", "", True),
    "isaac_lab_image_tag": (("isaac_lab_image", "tag"), r"^([A-Za-z0-9_][A-Za-z0-9._-]{0,127})?$", "", True),
    "isaacsim_archive_mirror_s3_uri": (("isaacsim_archive_mirror_s3_uri",),
                                       r"^(s3://[a-z0-9][a-z0-9.-]{1,61}[a-z0-9](/[A-Za-z0-9._-]+){1,40})?$", "", False),
    "edh_endpoint": (("edh", "endpoint"), r"^(https://[A-Za-z0-9.-]+(:[0-9]{1,5})?)?$", "", False),
    "edh_tls_pin_sha256": (("edh", "tls_pin_sha256"), r"^([0-9a-f]{64})?$", "", False),
    "edh_ca_bundle_b64": (("edh", "ca_bundle_b64"), r"^([A-Za-z0-9+/]+={0,2})?$", "", False),
    "edh_region": (("edh", "region"), r"^([a-z]{2}(-[a-z]+)+-[0-9]{1,2})?$", "", False),
    "subid_base": (("subordinate_ids", "base"), (65536, 2 ** 31), 1048576, False),
    "subid_uid_offset": (("subordinate_ids", "uid_offset"), (1, 2 ** 31), 5001, False),
    "directory_max_id": (("subordinate_ids", "directory_max_id"), (1000, 2 ** 31), 65533, False),
    "image_bake_project": (("image_bake_project",), r"^[A-Za-z0-9_-]{1,64}$", "pai-image-bake", False),
}
# Rendered into every document's block: the target checks and the release floor need them.
BLOCK_SITE_KEYS = ("cluster_id", "settings_parameter", "image_bake_project")
SUBID_COUNT = 65536


class RenderError(ValueError):
    """The sources, the site file or a rendered document break a rule (nothing is written)."""


# ------------------------------------------------------------------------------------------------ text rules

def sha16(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def strip(text: str) -> str:
    """Drop full-line comments ('#' alone, or '# ...', indented or not) and collapse runs of blank lines.

    '#!' and '#%' lines stay (shebangs inside here-documents, the '#%Module' cookie of modulefiles). Blank lines
    stay as single separators, because some files that the scripts write (apt preferences) need them.
    """
    out = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped == "#" or stripped.startswith("# "):
            continue
        if not stripped:
            if out and out[-1] != "":
                out.append("")
            continue
        out.append(line.rstrip())
    while out and out[-1] == "":
        out.pop()
    return "\n".join(out) + "\n"


def quote(value: str, what: str) -> str:
    """A single-quoted shell word; values are validated, so this only guards the rule."""
    if any(c in value for c in "'\\\n\r\0") or not value.isascii():
        raise RenderError(f"{what}: a value may not contain quotes, backslashes, newlines or non-ASCII characters")
    return f"'{value}'"


def escaped_size(content: str) -> int:
    return len(content.encode("utf-8")) + 5 * sum(content.count(c) for c in "<>&")


# ------------------------------------------------------------------------------------------------- loading

def load_versions(path: Path) -> dict:
    versions: dict = {}
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = re.match(r"^([A-Z][A-Z0-9_]*)=(.*)$", line)
        if not match:
            raise RenderError(f"versions.env:{number}: not a KEY=VALUE line")
        key, value = match.groups()
        if key in versions:
            raise RenderError(f"versions.env:{number}: {key} is set twice")
        if value != value.strip() or any(c in value for c in "'\"\\$`"):
            raise RenderError(f"versions.env:{number}: {key} has quotes, backslashes, '$' or outer spaces")
        for suffix, rule in VALUE_CLASSES:
            if key.endswith(suffix):
                if not re.match(rule, value):
                    raise RenderError(f"versions.env:{number}: {key}={value!r} does not match its class {suffix}")
                break
        else:
            raise RenderError(f"versions.env:{number}: {key} has no known value class (its suffix names one)")
        versions[key] = value
    if "PAI_DESKTOP_RELEASE" not in versions:
        raise RenderError("versions.env: PAI_DESKTOP_RELEASE is missing")
    return versions


def load_site(data: dict) -> dict:
    """Validate a site file (already parsed) and return the flat values."""
    if not isinstance(data, dict) or data.get("schema") != SITE_SCHEMA:
        raise RenderError(f"site file: schema must be {SITE_SCHEMA}")
    known_top = {path[0] for path, *_ in SITE_KEYS.values()} | {"schema", "_comment"}
    unknown = set(data) - known_top
    if unknown:
        raise RenderError(f"site file: unknown keys {sorted(unknown)}")
    for group in ("pai_cli", "isaac_lab_image", "edh", "subordinate_ids"):
        if group in data:
            if not isinstance(data[group], dict):
                raise RenderError(f"site file: {group} must be an object")
            allowed = {path[1] for path, *_ in SITE_KEYS.values() if path[0] == group} | {"_comment"}
            extra = set(data[group]) - allowed
            if extra:
                raise RenderError(f"site file: unknown keys in {group}: {sorted(extra)}")
    site = {}
    for key, (path, rule, default, _content) in SITE_KEYS.items():
        node = data
        for part in path:
            node = node.get(part) if isinstance(node, dict) else None
        value = default if node is None else node
        if value is None:
            raise RenderError(f"site file: {'.'.join(path)} is required")
        if isinstance(rule, tuple):
            if isinstance(value, bool) or not isinstance(value, int) or not rule[0] <= value <= rule[1]:
                raise RenderError(f"site file: {'.'.join(path)} must be an integer from {rule[0]} to {rule[1]}")
            value = str(value)
        elif not isinstance(value, str) or not re.match(rule, value):
            raise RenderError(f"site file: {'.'.join(path)} does not match {rule}")
        site[key] = value
    base, offset, top = int(site["subid_base"]), int(site["subid_uid_offset"]), int(site["directory_max_id"])
    if base <= top or offset > top:
        raise RenderError("site file: subordinate_ids.base must be above directory_max_id, and uid_offset at most it")
    if base + (top - offset + 1) * SUBID_COUNT > 2 ** 32 - 2:
        raise RenderError("site file: the subordinate ID ranges of the highest directory ID pass 2^32 - 2")
    if site["edh_tls_pin_sha256"] and site["edh_ca_bundle_b64"]:
        raise RenderError("site file: set edh.tls_pin_sha256 or edh.ca_bundle_b64, not both")
    if len(site["edh_ca_bundle_b64"]) > 16384:
        raise RenderError("site file: edh.ca_bundle_b64 is longer than 16384 characters")
    if site["edh_ca_bundle_b64"]:
        try:
            pem = base64.b64decode(site["edh_ca_bundle_b64"], validate=True).decode("ascii")
        except (binascii.Error, UnicodeDecodeError) as exc:
            raise RenderError("site file: edh.ca_bundle_b64 is not base64 of a PEM file") from exc
        if "-----BEGIN CERTIFICATE-----" not in pem or "PRIVATE KEY" in pem:
            raise RenderError("site file: edh.ca_bundle_b64 must hold certificates only")
    if bool(site["isaac_lab_image_repository"]) != bool(site["isaac_lab_image_tag"]):
        raise RenderError("site file: isaac_lab_image needs both repository and tag, or neither")
    if bool(site["pai_cli_artifact_s3_uri"]) != bool(site["pai_cli_artifact_sha256"]):
        raise RenderError("site file: pai_cli needs both artifact_s3_uri and artifact_sha256, or neither")
    if re.match(r"(?i)^(aws|amazon|amzn)", site["document_prefix"]):
        raise RenderError("site file: SSM document names may not start with aws, amazon or amzn")
    return site


class Sources:
    """Everything render() reads from the folder: catalog, pins and the script sources."""

    def __init__(self, root: Path = HERE):
        self.root = Path(root)
        try:
            self.catalog = json.loads((self.root / "catalog.json").read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RenderError(f"catalog.json: {exc}") from exc
        if self.catalog.get("schema") != CATALOG_SCHEMA:
            raise RenderError(f"catalog.json: schema must be {CATALOG_SCHEMA}")
        if LIBRARY_KEY in self.catalog["documents"]:
            raise RenderError(f"catalog.json: the key {LIBRARY_KEY} is reserved for the runtime library")
        self.versions = load_versions(self.root / "versions.env")
        self.files: dict = {}
        names = {PRELUDE_CORE, PRELUDE_LOG, HELPER_CORE, HELPER_MAIN, *HELPER_PARTS.values()}
        for doc in self.catalog["documents"].values():
            names.update(step["file"] for step in doc["steps"])
            for step in doc["steps"]:
                for embedded in step.get("embed", []):
                    if not EMBED_RE.match(str(embedded)):
                        raise RenderError(f"{embedded}: an embedded file lives in image/ (catalog.json, embed)")
                    names.add(embedded)
        for name in sorted(names):
            path = self.root / name
            if not path.is_file():
                raise RenderError(f"{name}: missing")
            text = path.read_text(encoding="utf-8")
            if not text.isascii():
                raise RenderError(f"{name}: non-ASCII characters")
            for delimiter in (BLOCK_DELIM, HELPER_DELIM, EMBED_DELIM):
                if delimiter in text:
                    raise RenderError(f"{name}: contains the reserved here-document delimiter {delimiter}")
            self.files[name] = text

    def text(self, name: str) -> str:
        return strip(self.files[name])

    def embedded(self, step) -> str:
        """The files a step installs verbatim (catalog.json ``embed``), as read-only variables PAI_EMBED_<NAME>."""
        out = ""
        for name in step.get("embed", []):
            variable = "PAI_EMBED_" + re.sub(r"[^A-Z0-9]", "_", Path(name).name.upper())
            out += f"IFS= read -r -d '' {variable} <<'{EMBED_DELIM}' || true\n{self.files[name]}{EMBED_DELIM}\n"
            out += f"readonly {variable}\n"
        return out

    def helper(self, parts) -> str:
        return self.text(HELPER_CORE) + "".join(self.text(HELPER_PARTS[p]) for p in parts) + self.text(HELPER_MAIN)


# ------------------------------------------------------------------------------------------------ rendering

class Rendered:
    """The rendered documents: ``content[key]`` is the exact text sent to SSM, ``manifest`` describes them."""

    def __init__(self):
        self.content: dict = {}
        self.objects: dict = {}
        self.manifest: dict = {}
        self.scripts: dict = {}     # (document, step) -> rendered script
        self.library = ""           # the runtime library's code
        self.blocks: dict = {}      # document -> its block


def _parameters(catalog: dict, doc: dict, step_names: list) -> dict:
    out = {}
    for name, type_key in doc.get("parameters", {}).items():
        if not re.match(r"^[A-Z][A-Za-z]{1,30}$", name):
            raise RenderError(f"parameter {name}: invalid name")
        spec = copy.deepcopy(catalog["parameters"][type_key])
        if spec.pop("allowedValuesFrom", None) == "steps":
            spec["allowedValues"] = step_names
        param = {"type": "String", "default": spec["default"], "description": spec["description"],
                 "interpolationType": "ENV_VAR"}
        if "allowedPattern" in spec:
            pattern = spec["allowedPattern"]
            if not (pattern.startswith("^") and pattern.endswith("$")) or RE2_UNSAFE.search(pattern):
                raise RenderError(f"parameter {name}: the pattern must be anchored and RE2-compatible")
            if not re.fullmatch(pattern, spec["default"]):
                raise RenderError(f"parameter {name}: the default does not match its pattern")
            param["allowedPattern"] = pattern
        else:
            values = spec["allowedValues"]
            if spec["default"] not in values or any(not re.match(r"^[a-z0-9-]+$", v) for v in values):
                raise RenderError(f"parameter {name}: invalid allowed values")
            param["allowedValues"] = values
        out[name] = param
    return out


def _reach_hosts(spec_list: list, versions: dict, site: dict) -> list:
    hosts = []
    for spec in spec_list:
        kind, _, name = spec.partition(":")
        if kind == "pin":
            value = versions[name]
            hosts += value.split() if name.endswith("_HOSTS") else [urlsplit(value).hostname]
        elif kind == "site":
            hosts.append(urlsplit(site[name]).hostname)
        elif kind == "host":
            hosts.append(name)
        elif kind == "aws":
            hosts.append(f"{name}.AWSREGION.AWSDOMAIN")
        else:
            raise RenderError(f"reach: unknown entry {spec}")
    for host in hosts:
        if not host or not re.match(r"^[a-z0-9][a-z0-9.-]*(\.AWSREGION\.AWSDOMAIN|\.[a-z]{2,})$", host):
            raise RenderError(f"reach: invalid host {host!r}")
    return list(dict.fromkeys(hosts))


def render(site_data: dict, root: Path = HERE) -> Rendered:
    """Render every document of catalog.json, and the runtime library, for one site file. Raises RenderError."""
    src = Sources(root)
    site = load_site(site_data)
    catalog, versions = src.catalog, src.versions
    documents = catalog["documents"]
    release = versions["PAI_DESKTOP_RELEASE"]
    prelude_rev = sha16(src.text(PRELUDE_CORE) + src.text(HELPER_CORE))
    runtime_sources = sha16("".join(src.text(n) for n in (PRELUDE_CORE, PRELUDE_LOG, HELPER_CORE, HELPER_MAIN,
                                                           *HELPER_PARTS.values())))
    step_names = sorted({s["name"] for d in documents.values() for s in d["steps"] if s["kind"] != "op"})
    names = {key: site["document_prefix"] + key for key in [*documents, LIBRARY_KEY]}
    for key, name in names.items():
        if not DOC_NAME_RE.match(name):
            raise RenderError(f"document name {name}: must match {DOC_NAME_RE.pattern}")

    # Pass 1: validate the catalog and compute every step revision and document revision.
    plan = {}
    known_stages = {s.get("stage") for d in documents.values() for s in d["steps"]} - {None}
    for key, doc in documents.items():
        if not KEY_RE.match(key) or doc["kind"] not in ("setup", "addon", "op", "image"):
            raise RenderError(f"document {key}: invalid key or kind")
        if doc["target"] not in TARGETS or doc.get("runtime") not in ("library", "inline"):
            raise RenderError(f"document {key}: unknown target or runtime")
        steps = doc["steps"]
        if not steps or (len(steps) == 1) != (steps[0]["kind"] == "op") or (len(steps) == 1) != (doc["runtime"] == "inline"):
            raise RenderError(f"document {key}: exactly the one-step documents carry their runtime inline")
        step_list = [s["name"] for s in steps]
        if len(set(step_list)) != len(step_list) or not all(STEP_NAME_RE.match(n) for n in step_list):
            raise RenderError(f"document {key}: step names must be unique and look like s20-base")
        if len(steps) > 1 and (steps[-1]["kind"] != "finally" or any(s["kind"] == "finally" for s in steps[:-1])):
            raise RenderError(f"document {key}: the finally step must be the last one, and only it")
        params = _parameters(catalog, doc, step_names)
        revs = {}
        for step in steps:
            where = f"{key}/{step['name']}"
            if step["kind"] not in KINDS:
                raise RenderError(f"{where}: unknown kind {step['kind']}")
            if not TIMEOUT_BOUNDS[0] <= step["timeout"] <= TIMEOUT_BOUNDS[1]:
                raise RenderError(f"{where}: timeout outside {TIMEOUT_BOUNDS}")
            if step.get("onFailure") not in (None, "exit"):
                raise RenderError(f"{where}: onFailure is exit or absent")
            if step["kind"] in ("revision", "addon") and not step.get("stage"):
                raise RenderError(f"{where}: a {step['kind']} step names its stage")
            for pin in step.get("uses", []):
                if pin not in versions:
                    raise RenderError(f"{where}: uses {pin}, which versions.env does not define")
            for name in step.get("site", []):
                if name not in SITE_KEYS or name in BLOCK_SITE_KEYS:
                    raise RenderError(f"{where}: unknown site value {name}, or one that every document carries")
            for req in step.get("requires", []):
                if req not in known_stages:
                    raise RenderError(f"{where}: requires unknown stage {req}")
            pins = "".join(f"PIN_{k}={versions[k]}\n" for k in sorted(step.get("uses", [])))
            content = "".join(f"SITE_{k}={site[k]}\n" for k in sorted(step.get("site", [])) if SITE_KEYS[k][3])
            revs[step["name"]] = sha16(prelude_rev + "\n" + pins + "\n" + content + "\n" + src.text(step["file"])
                                       + src.embedded(step))
        schema = json.dumps(params, sort_keys=True, separators=(",", ":"))
        doc_rev = sha16("".join(f"{n}={revs[n]}\n" for n in sorted(revs)) + schema + f"\nrelease={release}\n"
                        + runtime_sources)
        plan[key] = (params, revs, doc_rev)

    expect = {s["stage"]: plan["setup"][1][s["name"]] for s in documents["setup"]["steps"] if s["kind"] == "revision"}
    expect_addons = {s["stage"]: plan[k][1][s["name"]] for k, d in documents.items() for s in d["steps"]
                     if s["kind"] == "addon"}
    reach = {}
    for doc in documents.values():
        for step in doc["steps"]:
            if step.get("reach"):
                specs = step["reach"]
                if step.get("stage") == "isaacsim" and site["isaacsim_archive_mirror_s3_uri"]:
                    specs = ["aws:s3"]
                if step.get("stage") == "pai" and site["pai_cli_artifact_s3_uri"]:
                    specs = ["aws:s3"] + [s for s in specs if s != "site:pai_cli_repository"]
                reach[step.get("stage") or step["name"]] = _reach_hosts(specs, versions, site)
    context = {
        "release": release, "prelude_rev": prelude_rev, "setup_rev": plan["setup"][2], "names": names,
        "expect": " ".join(f"{k}={v}" for k, v in expect.items()),
        "expect_addons": " ".join(f"{k}={v}" for k, v in expect_addons.items()),
        "reach": ";".join(f"{stage}={','.join(hosts)}" for stage, hosts in sorted(reach.items())),
        "stages": " ".join(expect), "steps": " ".join(step_names),
    }

    out = Rendered()
    out.library = (src.text(PRELUDE_CORE) + src.text(PRELUDE_LOG)
                   + f"IFS= read -r -d '' PAI_PY_SRC <<'{HELPER_DELIM}' || true\n"
                   + src.helper(list(HELPER_PARTS)) + f"{HELPER_DELIM}\n")
    library = {"rev": sha16(out.library), "sha": sha256(out.library), "name": names[LIBRARY_KEY]}
    manifest_docs = {}
    for key, doc in documents.items():
        params, revs, doc_rev = plan[key]
        block = _block(key, doc, params, site, doc_rev, context)
        out.blocks[key] = block
        main_steps = []
        for index, step in enumerate(doc["steps"]):
            script = _script(src, key, doc, step, index, revs[step["name"]], block, library, site, versions)
            out.scripts[(key, step["name"])] = script
            inputs = {"timeoutSeconds": str(step["timeout"])}
            if step["kind"] == "finally":
                inputs["finallyStep"] = True
            elif step.get("onFailure"):
                inputs["onFailure"] = step["onFailure"]
            inputs["runCommand"] = [script]
            main_steps.append({"action": "aws:runShellScript", "name": ssm_step_name(step["name"]),
                               "precondition": {"StringEquals": ["platformType", "Linux"]}, "inputs": inputs})
        description = (f"PAI desktop {key} {doc_rev} (release {release}) for EDH cluster {site['cluster_id']}: "
                       f"{doc['summary']}. Never installs a GPU driver or changes the kernel.")
        obj = {"schemaVersion": "2.2", "description": description}
        if params:
            obj["parameters"] = params
        obj["mainSteps"] = main_steps
        _emit(out, manifest_docs, key, obj, {
            "name": names[key], "kind": doc["kind"], "target": doc["target"], "doc_rev": doc_rev,
            "runtime": doc["runtime"], "block_rev": sha16(block),
            "parameters": {n: {k: v for k, v in p.items() if k != "description"} for n, p in params.items()},
            "steps": [{"name": s["name"], "plugin": ssm_step_name(s["name"]), "kind": s["kind"],
                       "stage": s.get("stage", ""), "rev": revs[s["name"]],
                       "timeout": s["timeout"], "on_failure": s.get("onFailure", ""),
                       "finally": s["kind"] == "finally"} for s in doc["steps"]],
        })
    library_obj = {"schemaVersion": "2.2",
                   "description": (f"PAI desktop runtime library {library['rev']} (release {release}) for EDH "
                                   f"cluster {site['cluster_id']}: shared code of the PAI desktop documents, read with "
                                   "ssm:GetDocument and checked by SHA-256. Not a command: its only step is exit 0."),
                   "mainSteps": [{"action": "aws:runShellScript", "name": "library",
                                  "precondition": {"StringEquals": ["platformType", "Linux"]},
                                  "inputs": {"timeoutSeconds": "60", "runCommand": ["exit 0", out.library]}}]}
    _emit(out, manifest_docs, LIBRARY_KEY, library_obj, {
        "name": names[LIBRARY_KEY], "kind": "library", "target": "", "doc_rev": library["rev"], "runtime": "",
        "library_sha256": library["sha"], "parameters": {}, "steps": []})
    user_docs = [k for k, d in documents.items() if d["kind"] in ("setup", "addon", "op")]
    out.manifest = {
        "schema": MANIFEST_SCHEMA, "release": int(release), "prelude_rev": prelude_rev,
        "cluster_id": site["cluster_id"], "settings_parameter": site["settings_parameter"],
        "pai_cli_commit": site["pai_cli_commit"],
        "site_sha256": hashlib.sha256(json.dumps(site, sort_keys=True).encode()).hexdigest(),
        "setup_revision": plan["setup"][2], "stages": expect, "addons": expect_addons,
        # The non-secret site values that the deployment's policies and checks need (the CA bundle stays out).
        "site": {k: site[k] for k in ("cluster_id", "document_prefix", "settings_parameter", "pai_cli_repository",
                                      "pai_cli_commit", "pai_cli_artifact_s3_uri", "pai_cli_artifact_sha256",
                                      "isaac_lab_image_repository", "isaac_lab_image_tag",
                                      "isaacsim_archive_mirror_s3_uri", "image_bake_project")},
        "library": LIBRARY_KEY, "user_documents": user_docs,
        "image_documents": [k for k in documents if k not in user_docs], "documents": manifest_docs,
    }
    return out


def _emit(out: Rendered, manifest_docs: dict, key: str, obj: dict, info: dict) -> None:
    content = json.dumps(obj, separators=(",", ":"), ensure_ascii=True)
    check_document(key, content)
    out.content[key] = content
    out.objects[key] = obj
    info.update(file=f"documents/{key}.json", sha256=hashlib.sha256(content.encode("utf-8")).hexdigest(),
                size=len(content.encode("utf-8")), size_escaped=escaped_size(content))
    manifest_docs[key] = info


def _block(key, doc, params, site, doc_rev, ctx) -> str:
    """The per-document constants: identity, parameter rules, expected revisions, egress hosts, site rules."""
    lines = [
        f"readonly PAI_RELEASE={quote(ctx['release'], 'release')} PAI_DOC={quote(key, 'doc')} "
        f"PAI_DOC_NAME={quote(ctx['names'][key], 'name')} PAI_KIND={quote(doc['kind'], 'kind')}",
        f"readonly PAI_TARGET_RULE={quote(doc['target'], 'target')} PAI_DOC_REV='{doc_rev}' "
        f"PAI_PRELUDE_REV='{ctx['prelude_rev']}' PAI_SETUP_REV='{ctx['setup_rev']}'",
        f"readonly PAI_PARAMS={quote(' '.join(params), 'params')} PAI_STAGES_ALL={quote(ctx['stages'], 'stages')}",
        f"readonly PAI_STEPS={quote(ctx['steps'], 'steps')}",
        f"readonly PAI_EXPECT={quote(ctx['expect'], 'expect')}",
        f"readonly PAI_EXPECT_ADDONS={quote(ctx['expect_addons'], 'expect')}",
        f"readonly PAI_REACH={quote(ctx['reach'], 'reach')}",
    ]
    for name, param in params.items():
        rule = param.get("allowedPattern") or "|" + "|".join(param["allowedValues"]) + "|"
        lines.append(f"readonly PAI_P_{name}={quote(rule, name)}")
    for name in BLOCK_SITE_KEYS:
        lines.append(f"readonly SITE_{name.upper()}={quote(site[name], name)}")
    used = set(BLOCK_SITE_KEYS) | {n for s in doc["steps"] for n in s.get("site", [])}
    for name in sorted(used):
        rule = SITE_KEYS[name][1]
        lines.append(f"readonly PAI_S_{name.upper()}={quote(rule if isinstance(rule, str) else '^[0-9]{1,10}$', name)}")
    return "\n".join(lines) + "\n"


def _script(src, key, doc, step, index, rev, block, library, site, versions) -> str:
    requires = " ".join(step.get("requires", []))
    block_rev = sha16(block)
    head = [
        "#!/bin/bash",
        f"readonly PAI_STEP={quote(step['name'], 'step')} PAI_STEP_KIND={quote(step['kind'], 'kind')} "
        f"PAI_STAGE={quote(step.get('stage', ''), 'stage')} PAI_STAGE_REV='{rev}' PAI_REQUIRES={quote(requires, 'req')} "
        f"PAI_GPU_STEP='{1 if step.get('gpu') else 0}' PAI_LIB_REV='{library['rev']}' PAI_BLOCK_REV='{block_rev}'",
    ]
    for pin in sorted(step.get("uses", [])):
        head.append(f"readonly PIN_{pin}={quote(versions[pin], pin)}")
    for name in sorted(step.get("site", [])):
        head.append(f"readonly SITE_{name.upper()}={quote(site[name], name)}")
    body = src.embedded(step) + src.text(step["file"])
    if doc["runtime"] == "inline":
        runtime = (src.text(PRELUDE_CORE) + (src.text(PRELUDE_LOG) if doc.get("log") else "")
                   + f"IFS= read -r -d '' PAI_PY_SRC <<'{HELPER_DELIM}' || true\n" + src.helper(doc["helper"])
                   + f"{HELPER_DELIM}\n")
        return "\n".join(head) + "\n" + block + runtime + body
    if index == 0:
        # The first step: the block (also kept as text for the later steps) and the runtime library, read with the
        # instance role and used only when its SHA-256 is the pinned one.
        loader = (
            f"IFS= read -r -d '' PAI_BLOCK <<'{BLOCK_DELIM}' || true\n{block}{BLOCK_DELIM}\n"
            "eval \"$PAI_BLOCK\"\n"
            "pai_t=$(curl --proto '=http' -sf --noproxy '*' --max-time 2 -X PUT -H 'X-aws-ec2-metadata-token-ttl-seconds: 300' "
            "http://169.254.169.254/latest/api/token) || { echo 'FATAL: instance metadata (IMDSv2) does not answer'; exit 65; }\n"
            "pai_r=$(curl --proto '=http' -sf --noproxy '*' --max-time 2 -H \"X-aws-ec2-metadata-token: $pai_t\" "
            "http://169.254.169.254/latest/meta-data/placement/region) || { echo 'FATAL: no Region in instance metadata'; exit 65; }\n"
            f"IFS= read -r -d '' PAI_RUNTIME < <(aws ssm get-document --region \"$pai_r\" --name '{library['name']}' "
            "--query Content --output text 2>/dev/null | python3 -I -c "
            "'import json, sys; sys.stdout.write(json.load(sys.stdin)[\"mainSteps\"][0][\"inputs\"][\"runCommand\"][1])' "
            "2>/dev/null) || true\n"
            f"if [[ \"$(printf '%s' \"$PAI_RUNTIME\" | sha256sum)\" != '{library['sha']}  -' ]]; then\n"
            f"  echo 'FATAL: the PAI desktop runtime library {library['name']} is missing, unreadable with the desktop "
            "role (ssm:GetDocument), or of another release (an update may be under way): try again later; nothing was "
            "changed'; exit 69\nfi\n"
            "unset pai_t pai_r\neval \"$PAI_RUNTIME\"\n")
    else:
        if step["kind"] == "finally":
            refuse = ("echo '{\"pai\":\"desktop-finish\",\"doc\":\"" + key + "\",\"result\":\"refused\","
                      "\"reason\":\"no verified PAI run on this machine; nothing was changed\"}'; exit 0")
        else:
            refuse = "echo 'FATAL: the PAI desktop runtime of this run is missing: run it again'; exit 69"
        loader = (f"PAI_LIBDIR={LIB_DIR}\n"
                  f"if [[ -f $PAI_LIBDIR/{block_rev}.sh && ! -L $PAI_LIBDIR/{block_rev}.sh && "
                  f"-f $PAI_LIBDIR/{library['rev']}.sh && ! -L $PAI_LIBDIR/{library['rev']}.sh ]]; then\n"
                  f"  . \"$PAI_LIBDIR/{block_rev}.sh\"; . \"$PAI_LIBDIR/{library['rev']}.sh\"\n"
                  f"else\n  {refuse}\nfi\n")
    return "\n".join(head) + "\n" + loader + body


def check_document(key: str, content: str) -> None:
    size, escaped = len(content.encode("utf-8")), escaped_size(content)
    if size > SIZE_LIMIT:
        raise RenderError(f"document {key}: {size} bytes, more than the {SIZE_LIMIT}-byte gate")
    if escaped > SSM_LIMIT:
        raise RenderError(f"document {key}: {escaped} bytes once < > & are escaped, more than SSM's {SSM_LIMIT}")
    if "{{" in content or "@@" in content:
        raise RenderError(f"document {key}: contains '{{{{' or '@@' (no parameter substitution, no placeholders)")
    obj = json.loads(content)
    for step in obj["mainSteps"]:
        for script in step["inputs"]["runCommand"]:
            if XTRACE_RE.search(script):
                raise RenderError(f"document {key}/{step['name']}: xtrace would print every command")
        if not step["inputs"]["runCommand"][0].startswith(("#!/bin/bash\n", "exit 0")):
            raise RenderError(f"document {key}/{step['name']}: a script must start with #!/bin/bash")


# ------------------------------------------------------------------------------------------------ writing

def write(rendered: Rendered, out: Path) -> list:
    """Write documents/, review/ and manifest.json atomically; documents that no longer exist are removed."""
    out = Path(out)
    docs, review = out / "documents", out / "review"
    docs.mkdir(parents=True, exist_ok=True)
    written = [_atomic(docs / f"{key}.json", content) for key, content in rendered.content.items()]
    for stale in docs.glob("*.json"):
        if stale.stem not in rendered.content:
            stale.unlink()
    shutil.rmtree(review, ignore_errors=True)
    review.mkdir()
    _atomic(review / "runtime.sh", rendered.library)
    for (doc, step), script in rendered.scripts.items():
        (review / doc).mkdir(exist_ok=True)
        _atomic(review / doc / f"{step}.sh", script)
    written.append(_atomic(out / "manifest.json", json.dumps(rendered.manifest, indent=2, sort_keys=True) + "\n"))
    return written


def _atomic(path: Path, text: str) -> Path:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)
    return path


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Render the PAI desktop SSM Command documents.")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--site", type=Path, help="site file (pai.edh.desktop-site/1) of one EDH cluster")
    group.add_argument("--example", action="store_true", help="use site.example.json (neutral placeholders)")
    parser.add_argument("--out", type=Path, default=HERE / "build", help="output folder (default: ./build)")
    parser.add_argument("--check", action="store_true", help="render and check only; write nothing")
    args = parser.parse_args(argv)
    path = HERE / "site.example.json" if args.example else args.site
    try:
        site = json.loads(path.read_text(encoding="utf-8"))
        rendered = render(site)
    except (OSError, ValueError) as exc:
        print(f"render: {exc}", file=sys.stderr)
        return 2
    for key, info in rendered.manifest["documents"].items():
        print(f"{key:22} {info['name']:56} {info['doc_rev']}  {info['size']:6d} bytes ({info['size_escaped']} escaped)")
    if args.check:
        print(f"release {rendered.manifest['release']}: all {len(rendered.content)} documents pass (nothing written)")
        return 0
    for written in write(rendered, args.out):
        print(f"wrote {written}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
