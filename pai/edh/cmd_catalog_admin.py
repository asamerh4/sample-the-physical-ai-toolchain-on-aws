"""`pai edh admin catalog images`: the run-contract layer and the image lock of the training-job catalog.

The PAI administrator runs it with AWS credentials, once per image version, as part of deploying the catalog
(before ``terraform -chdir=edh-on-aws/infra apply``). It is not a step of the EDH side's one-time setup.

Resolve
    For every image key that the chosen entries use (default: the entries on by default in the catalog lock), it
    finds the base image in this account's Amazon ECR: ``{project}`` in the catalog's repository becomes
    ``--project-name``, then the exact ``tag``, or the newest pushed tag that matches ``tag_pattern``. It reads the
    manifest and the image configuration (``ecr:BatchGetImage``, ``ecr:GetDownloadUrlForLayer``), checks the
    digests, selects linux/amd64 from a manifest list, and reads the labels ``ai.pai.run-contract`` and
    ``ai.pai.feature.*``. The image lock takes the contract and the features from those labels, never from the
    catalog's claim.

Build (``--build``, for the keys whose entries want the run contract)
    The layered tag is ``<base tag>-pairun1-<build>-<first 8 hex of the base digest>``. ``<build>`` is the first
    8 hex of the SHA-256 over ``pai_run.py``, the shim template and the interpreter path baked into the shim, so a
    change to any of them gets a new tag. An existing layered tag is reused when its label ``ai.pai.base-digest``
    names the same base image; one that names another base image is refused (exit 8): the builder never moves a
    tag and never deletes an image.

    ``registry`` (default) appends one deterministic layer inside ECR: a tar with mtime 0 and owner 0:0 that holds
    the shim ``/usr/local/lib/pai/pai-run`` (0755: the base image's ENTRYPOINT and the key's Python baked in),
    ``/usr/local/lib/pai/pai_run.py`` (0644) and ``/etc/pai/entrypoint.json`` (0644: the base image's
    Entrypoint, Cmd, WorkingDir and User), gzipped with mtime 0. It uploads the blobs that ECR does not have yet,
    writes a new configuration (ENTRYPOINT the shim, CMD unchanged, the four ``ai.pai.*`` labels, one more
    ``rootfs.diff_ids`` entry and one ``history`` entry) and puts a manifest of the base image's media type
    (Docker v2 schema 2 or OCI). Nothing is pulled, so it takes seconds.

    ``podman`` and ``docker`` build ``FROM <repository>@<base digest>`` with the same files and labels from
    ``edh-on-aws/catalog/job-layer/Containerfile``, which declares the base image's CMD again after the new
    ENTRYPOINT. They pull the base image. The ECR password reaches the runtime only in an owner-only temporary
    auth file that is removed afterwards, never on a command line.

Lock (``--write-lock [FILE]``)
    Writes ``edh-on-aws/infra/catalog-images.auto.tfvars.json`` (or FILE): ``{"catalog_images": {key: {uri,
    tag, base_uri, base_tag, contract, features, platform, resolved_at}}}``, every ``uri`` pinned by digest. Keys
    that were not processed, or that failed this time, keep their previous value. It prints every digest change
    against the previous lock and warns when a repository has a count-based lifecycle rule (it could expire a
    pinned digest), when the newest pattern-matched tag changed, and when the file is not git-ignored (it names
    the account's registry; never commit it).

``--dry-run`` makes the read calls only and writes nothing: no blob, no tag, no lock file.

AWS permissions (read and push on the catalog repositories only): ``ecr:GetAuthorizationToken`` (the podman and
docker builders), ``ecr:DescribeRepositories``, ``ecr:DescribeImages``, ``ecr:BatchGetImage``,
``ecr:GetDownloadUrlForLayer``, ``ecr:BatchCheckLayerAvailability``, ``ecr:GetLifecyclePolicy``, and with
``--build`` ``ecr:InitiateLayerUpload``, ``ecr:UploadLayerPart``, ``ecr:CompleteLayerUpload`` and
``ecr:PutImage``. No EDH token is used.
"""

from __future__ import annotations

import difflib
import gzip
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import ssl
import subprocess
import tarfile
import tempfile
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import click

LOCK_SCHEMA = "pai.edh/job-catalog-lock-v1"
DEFAULT_LOCK = "edh-on-aws/catalog/catalog.lock.json"
DEFAULT_IMAGE_LOCK = "edh-on-aws/infra/catalog-images.auto.tfvars.json"
JOB_LAYER = "edh-on-aws/catalog/job-layer"
WRAPPER_FILE = "pai_run.py"
SHIM_TEMPLATE_FILE = "pai-run.sh"
CONTAINERFILE = "Containerfile"
LAYER_DIR = "usr/local/lib/pai"
SHIM_PATH = "/usr/local/lib/pai/pai-run"
ENTRYPOINT_JSON_PATH = "etc/pai/entrypoint.json"
DEFAULT_PROJECT = "physical-ai"
TAG_MARK = "pairun1"
LABEL_CONTRACT = "ai.pai.run-contract"
LABEL_BUILD = "ai.pai.run-contract.build"
LABEL_BASE_DIGEST = "ai.pai.base-digest"
LABEL_BASE_TAG = "ai.pai.base-tag"
FEATURE_PREFIX = "ai.pai.feature."
PLATFORM = "linux/amd64"
CONTRACTS = ("v1", "none")

DOCKER_MANIFEST = "application/vnd.docker.distribution.manifest.v2+json"
DOCKER_LIST = "application/vnd.docker.distribution.manifest.list.v2+json"
OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
OCI_INDEX = "application/vnd.oci.image.index.v1+json"
DOCKER_LAYER = "application/vnd.docker.image.rootfs.diff.tar.gzip"
OCI_LAYER = "application/vnd.oci.image.layer.v1.tar+gzip"
ACCEPTED_MEDIA_TYPES = [OCI_INDEX, OCI_MANIFEST, DOCKER_LIST, DOCKER_MANIFEST]
IMAGE_MANIFESTS = (DOCKER_MANIFEST, OCI_MANIFEST)
MANIFEST_LISTS = (DOCKER_LIST, OCI_INDEX)

TAG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$")
BASE_TAG_MAX = 97                        # with the 26 characters of the layer suffix: at most 123 of 128
REPOSITORY_RE = re.compile(r"^(?:[a-z0-9]+(?:[._-][a-z0-9]+)*/)*[a-z0-9]+(?:[._-][a-z0-9]+)*$")
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
PYTHON_RE = re.compile(r"^[A-Za-z0-9_./+-]{1,200}$")
KEY_RE = re.compile(r"^[a-z][a-z0-9-]{0,62}$")
PROJECT_RE = re.compile(r"^[a-z][a-z0-9-]{1,30}$")
REGION_RE = re.compile(r"^[a-z]{2}(?:-[a-z]+)+-\d+$")
ECR_HOST_RE = re.compile(r"^(?P<account>\d{12})\.dkr\.ecr\.(?P<region>[a-z0-9-]+)\.amazonaws\.com(?:\.cn)?$")
CONFIG_LIMIT = 8 * 1024 * 1024
EPOCH = "1970-01-01T00:00:00Z"

ADMIN_HELP = ("Administrator commands: the one-time setup, TLS pins, EDH users and software stacks (admin rights on "
              "EDH or AWS).")
CATALOG_HELP = "PAI administrator commands for the training-job catalog (AWS credentials, no EDH token)."
IAM_HINT = ("The PAI administrator needs, on the catalog repositories: ecr:DescribeRepositories, ecr:DescribeImages, "
            "ecr:BatchGetImage, ecr:GetDownloadUrlForLayer, ecr:BatchCheckLayerAvailability, ecr:GetLifecyclePolicy, "
            "and for --build ecr:InitiateLayerUpload, ecr:UploadLayerPart, ecr:CompleteLayerUpload and ecr:PutImage "
            "(plus ecr:GetAuthorizationToken for --builder podman or docker).")
README = "edh-on-aws/catalog/job-layer/README.md"


class CatalogImageError(Exception):
    """A failure with its exit code (``pai.edh.output`` codes) and an optional hint."""

    def __init__(self, code: int, message: str, hint: str | None = None):
        super().__init__(message)
        self.code, self.message, self.hint = code, message, hint


def _usage(message: str, hint: str | None = None) -> CatalogImageError:
    return CatalogImageError(2, message, hint)


def _sha256(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _utc(moment: datetime | None = None) -> str:
    moment = moment or datetime.now(timezone.utc)
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _short(digest: str | None) -> str:
    return (digest[:19] + "...") if digest else "-"


# ----------------------------------------------------------------------------------------------- the catalog lock

@dataclass
class ImageKey:
    """One image key of the catalog lock, as this run uses it."""

    key: str
    repository: str
    tag: str | None
    tag_pattern: str | None
    python: str
    entries: list = field(default_factory=list)
    wants_contract: bool = False
    needs_contract: list = field(default_factory=list)    # entries that cannot run without the contract
    needs_features: dict = field(default_factory=dict)    # entry -> ["name=value", ...]


def load_catalog_lock(path: Path) -> dict:
    """The compiled catalog lock (``pai edh catalog compile`` writes it); standard library JSON only."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise _usage(f"the catalog lock {path} does not exist",
                     hint="Compile it with `pai edh catalog compile`, or pass --lock FILE.") from None
    except (OSError, ValueError) as exc:
        raise _usage(f"cannot read the catalog lock {path}: {exc}") from None
    if not isinstance(data, dict) or data.get("schema") != LOCK_SCHEMA:
        raise _usage(f"{path} is not a training-job catalog lock (schema {LOCK_SCHEMA})")
    if not isinstance(data.get("images"), dict) or not isinstance(data.get("entries"), dict):
        raise _usage(f"{path} has no images or entries")
    return data


def _compiled(entry: Any) -> dict:
    if not isinstance(entry, dict):
        return {}
    compiled = entry.get("compiled")
    return compiled if isinstance(compiled, dict) else entry


def _entry_image(entry: Any) -> dict:
    image = _compiled(entry).get("image")
    return image if isinstance(image, dict) else {}


def _enabled_by_default(entry: Any) -> bool:
    compiled = _compiled(entry)
    value = compiled.get("enabled_by_default", entry.get("enabled_by_default") if isinstance(entry, dict) else None)
    return value is True


def _requires_contract(entry: Any) -> bool:
    image = _entry_image(entry)
    entrypoint = _compiled(entry).get("entrypoint")
    override = isinstance(entrypoint, dict) and bool(entrypoint.get("entrypoint"))
    return image.get("requires_contract") is True or override


def resolve_repository(template: str, project: str) -> str:
    repository = str(template or "").replace("{project}", project)
    if "{" in repository or not REPOSITORY_RE.match(repository):
        raise _usage(f"invalid image repository {template!r} in the catalog lock",
                     hint="Repositories may use only the {project} placeholder.")
    return repository


def select_keys(lock: Mapping, ids: Sequence[str], project: str, repositories: Mapping[str, str],
                tags: Mapping[str, str]) -> list:
    """The image keys to process, with the entries that use them. ``ids`` are entry ids or image keys; without any,
    the entries that are on by default."""
    entries, images = lock["entries"], lock["images"]
    chosen: dict = {}
    unknown = []
    if not ids:
        for entry_id in sorted(entries):
            if _enabled_by_default(entries[entry_id]):
                chosen[entry_id] = entries[entry_id]
    for item in ids:
        if item in entries:
            chosen[item] = entries[item]
        elif item in images:
            for entry_id in sorted(entries):
                if _entry_image(entries[entry_id]).get("key") == item:
                    chosen[entry_id] = entries[entry_id]
            chosen.setdefault("@" + item, {"compiled": {"image": {"key": item, "contract": "none"}}})
        else:
            unknown.append(item)
    if unknown:
        names = sorted(entries) + sorted(images)
        hints = [m for u in unknown for m in difflib.get_close_matches(u, names, n=1)]
        raise _usage(f"unknown catalog entry or image key: {', '.join(unknown)}",
                     hint=(f"Did you mean {', '.join(hints)}? " if hints else "") + "List: pai edh catalog list --all")
    for key in list(repositories) + list(tags):
        if key not in images:
            raise _usage(f"--repository/--tag name an image key that is not in the catalog lock: {key}",
                         hint="Image keys: " + ", ".join(sorted(images)))
    keys: dict = {}
    for entry_id, entry in chosen.items():
        image = _entry_image(entry)
        key = image.get("key")
        if not isinstance(key, str) or key not in images:
            raise _usage(f"catalog entry {entry_id} names no image key of the lock")
        if key not in keys:
            spec = images[key] if isinstance(images[key], dict) else {}
            python = str(spec.get("python") or "")
            if python and not PYTHON_RE.match(python):
                raise _usage(f"image key {key} has an invalid python path {python!r}")
            keys[key] = ImageKey(key=key,
                                 repository=repositories.get(key) or resolve_repository(spec.get("repository"),
                                                                                        project),
                                 tag=tags.get(key) or spec.get("tag") or None,
                                 tag_pattern=None if tags.get(key) else (spec.get("tag_pattern") or None),
                                 python=python)
        item = keys[key]
        if entry_id.startswith("@"):
            continue
        item.entries.append(entry_id)
        if image.get("contract") == "v1":
            item.wants_contract = True
        if _requires_contract(entry):
            item.needs_contract.append(entry_id)
        features = [f for f in image.get("requires_features") or [] if isinstance(f, str)]
        if features:
            item.needs_features[entry_id] = features
    for item in keys.values():
        if not item.tag and not item.tag_pattern:
            raise _usage(f"image key {item.key} has neither a tag nor a tag pattern")
        if item.tag:
            check_base_tag(item.tag)
    return [keys[k] for k in sorted(keys)]


def check_base_tag(tag: str) -> None:
    if tag == "latest":
        raise _usage("the catalog never uses the moving tag latest", hint="Pin a versioned tag with --tag KEY=TAG.")
    if not TAG_RE.match(tag) or len(tag) > BASE_TAG_MAX:
        raise _usage(f"invalid base tag {tag!r} (letters, digits, '.', '_' and '-', at most {BASE_TAG_MAX})")
    if f"-{TAG_MARK}-" in tag:
        raise _usage(f"{tag} is already a layered tag; name the base image's own tag")


def parse_pairs(values: Sequence[str], option: str, check: Callable[[str], None]) -> dict:
    pairs = {}
    for value in values:
        key, sep, item = str(value).partition("=")
        key, item = key.strip(), item.strip()
        if not sep or not KEY_RE.match(key) or not item:
            raise _usage(f"{option} expects KEY=VALUE, got {value!r}")
        check(item)
        pairs[key] = item
    return pairs


def _check_repository(value: str) -> None:
    if not REPOSITORY_RE.match(value):
        raise _usage(f"invalid ECR repository name {value!r}")


# ----------------------------------------------------------------------------------------------- the layer

@dataclass(frozen=True)
class LayerFiles:
    """The job layer's sources, read from the checkout."""

    wrapper: bytes
    shim_template: bytes
    containerfile: bytes

    def build_id(self, python: str) -> str:
        """First 8 hex of the SHA-256 over pai_run.py, the shim template and the Python baked into the shim."""
        digest = hashlib.sha256()
        for name, data in ((WRAPPER_FILE, self.wrapper), (SHIM_TEMPLATE_FILE, self.shim_template),
                           ("python", python.encode("utf-8"))):
            digest.update(f"{name}\0{len(data)}\0".encode("utf-8"))
            digest.update(data)
        return digest.hexdigest()[:8]


def read_layer_files(folder: Path) -> LayerFiles:
    try:
        return LayerFiles(wrapper=(folder / WRAPPER_FILE).read_bytes(),
                          shim_template=(folder / SHIM_TEMPLATE_FILE).read_bytes(),
                          containerfile=(folder / CONTAINERFILE).read_bytes())
    except OSError as exc:
        raise _usage(f"cannot read the job layer in {folder}: {exc}") from None


def render_shim(template: bytes, python: str, entrypoint: Sequence[str] | None) -> bytes:
    """The shim with the key's Python and the base image's ENTRYPOINT (shell-quoted) filled in."""
    text = template.decode("utf-8")
    if "@@PYTHON@@" not in text or "@@ORIGINAL@@" not in text:
        raise _usage(f"{JOB_LAYER}/{SHIM_TEMPLATE_FILE} lacks its @@PYTHON@@ or @@ORIGINAL@@ marker")
    if python and not PYTHON_RE.match(python):
        raise _usage(f"invalid python path {python!r}")
    words = [str(w) for w in entrypoint or []]
    if words:
        original = "  exec " + " ".join(shlex.quote(w) for w in words) + ' "$@"'
    else:
        original = ('  if [ "$#" -eq 0 ]; then\n'
                    '    echo "pai-run: the image has no ENTRYPOINT and no command to run" >&2\n'
                    '    exit 127\n'
                    '  fi\n'
                    '  exec "$@"')
    return text.replace("@@PYTHON@@", python).replace("@@ORIGINAL@@", original).encode("utf-8")


def entrypoint_record(config: Mapping) -> bytes:
    """``/etc/pai/entrypoint.json``: the base image's Entrypoint, Cmd, WorkingDir and User."""
    inner = config.get("config") if isinstance(config.get("config"), dict) else {}
    record = {"Entrypoint": inner.get("Entrypoint") or None, "Cmd": inner.get("Cmd") if inner.get("Cmd") else None,
              "WorkingDir": inner.get("WorkingDir") or "", "User": inner.get("User") or ""}
    return (json.dumps(record, indent=1, sort_keys=True) + "\n").encode("utf-8")


def layer_files(files: LayerFiles, python: str, config: Mapping) -> dict:
    """Path in the image -> (mode, content) of the three files."""
    inner = config.get("config") if isinstance(config.get("config"), dict) else {}
    return {
        f"{LAYER_DIR}/pai-run": (0o755, render_shim(files.shim_template, python, inner.get("Entrypoint"))),
        f"{LAYER_DIR}/{WRAPPER_FILE}": (0o644, files.wrapper),
        ENTRYPOINT_JSON_PATH: (0o644, entrypoint_record(config)),
    }


def build_layer(contents: Mapping[str, tuple]) -> tuple:
    """``(gzipped layer, diff id)``: a deterministic tar (mtime 0, owner 0:0, sorted) of the new folders and files.

    Only the new folders ``etc/pai`` and ``usr/local/lib/pai`` get an entry, so the layer never changes the mode
    or owner of a folder that the base image already has; container runtimes create missing parents themselves.
    """
    folders = sorted({path.rsplit("/", 1)[0] for path in contents})
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        items = [(f + "/", None) for f in folders] + [(p, contents[p]) for p in sorted(contents)]
        for name, item in sorted(items, key=lambda pair: pair[0].rstrip("/")):
            info = tarfile.TarInfo(name.rstrip("/"))
            info.mtime, info.uid, info.gid, info.uname, info.gname = 0, 0, 0, "", ""
            if item is None:
                info.type, info.mode = tarfile.DIRTYPE, 0o755
                tar.addfile(info)
            else:
                mode, data = item
                info.mode, info.size = mode, len(data)
                tar.addfile(info, io.BytesIO(data))
    tar_bytes = raw.getvalue()
    packed = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=packed, compresslevel=9, mtime=0) as archive:
        archive.write(tar_bytes)
    return packed.getvalue(), _sha256(tar_bytes)


def layered_config(base_config: Mapping, diff_id: str, labels: Mapping[str, str], build: str) -> bytes:
    """The new image configuration: ENTRYPOINT the shim, CMD unchanged, the labels, one more diff id and, when the
    base image keeps a history, one more history entry."""
    config = json.loads(json.dumps(base_config))
    inner = config.get("config")
    if not isinstance(inner, dict):
        inner = config["config"] = {}
    inner["Entrypoint"] = [SHIM_PATH]
    merged = dict(inner.get("Labels") or {})
    merged.update(labels)
    inner["Labels"] = merged
    rootfs = config.get("rootfs") if isinstance(config.get("rootfs"), dict) else {"type": "layers"}
    rootfs["diff_ids"] = list(rootfs.get("diff_ids") or []) + [diff_id]
    config["rootfs"] = rootfs
    if isinstance(config.get("history"), list):
        config["history"] = list(config["history"]) + [{
            "created": EPOCH, "created_by": f"pai edh admin catalog images (run-contract layer {build})",
            "comment": "PAI run contract: /usr/local/lib/pai/pai-run is the ENTRYPOINT"}]
    return json.dumps(config, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def layered_manifest(base_manifest: Mapping, media_type: str, config_bytes: bytes, layer: bytes) -> bytes:
    manifest = json.loads(json.dumps(base_manifest))
    descriptor = dict(manifest.get("config") or {})
    descriptor.update({"size": len(config_bytes), "digest": _sha256(config_bytes)})
    manifest["config"] = descriptor
    layer_type = OCI_LAYER if media_type == OCI_MANIFEST else DOCKER_LAYER
    manifest["layers"] = list(manifest.get("layers") or []) + [
        {"mediaType": layer_type, "size": len(layer), "digest": _sha256(layer)}]
    return json.dumps(manifest, indent=3).encode("utf-8")


def layer_labels(build: str, base_digest: str, base_tag: str) -> dict:
    return {LABEL_CONTRACT: "v1", LABEL_BUILD: build, LABEL_BASE_DIGEST: base_digest, LABEL_BASE_TAG: base_tag}


def target_tag(base_tag: str, build: str, base_digest: str) -> str:
    tag = f"{base_tag}-{TAG_MARK}-{build}-{base_digest.split(':', 1)[1][:8]}"
    if not TAG_RE.match(tag):
        raise _usage(f"the layered tag {tag} would be longer than 128 characters",
                     hint=f"Base tags may have at most {BASE_TAG_MAX} characters.")
    return tag


def render_containerfile(template: bytes, base_ref: str, labels: Mapping[str, str], cmd: Sequence[str] | None) -> bytes:
    text = template.decode("utf-8")
    for marker in ("@@BASE@@", "@@LABELS@@", "@@CMD@@"):
        if marker not in text:
            raise _usage(f"{JOB_LAYER}/{CONTAINERFILE} lacks its {marker} marker")

    def quoted(value: str) -> str:
        return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"') + '"'

    label_text = " \\\n      ".join(f"{name}={quoted(value)}" for name, value in labels.items())
    cmd_text = f"CMD {json.dumps(list(cmd))}" if cmd else "# The base image has no CMD."
    return (text.replace("@@BASE@@", base_ref).replace("@@LABELS@@", label_text).replace("@@CMD@@", cmd_text)
            .encode("utf-8"))


# ----------------------------------------------------------------------------------------------- ECR

def _error_code(exc: BaseException) -> str:
    response = getattr(exc, "response", None) or {}
    return str((response.get("Error") or {}).get("Code") or type(exc).__name__)


_NO_CREDENTIALS = ("NoCredentialsError", "PartialCredentialsError", "SSOTokenLoadError", "UnauthorizedSSOTokenError",
                   "TokenRetrievalError", "CredentialRetrievalError", "ProfileNotFound", "ExpiredToken",
                   "ExpiredTokenException", "UnrecognizedClientException", "InvalidClientTokenId",
                   "InvalidSignatureException")


def aws_error(exc: BaseException, what: str) -> CatalogImageError:
    name, code = type(exc).__name__, _error_code(exc)
    if name == "NoRegionError":
        return _usage(f"{what}: no AWS Region is set", hint="Pass --region <region> or set AWS_DEFAULT_REGION.")
    if name in _NO_CREDENTIALS or code in _NO_CREDENTIALS:
        return CatalogImageError(3, f"{what}: no usable AWS credentials ({code})",
                                 hint="Sign in to AWS as the PAI administrator (for example `aws sso login`).")
    if code in ("AccessDenied", "AccessDeniedException"):
        return CatalogImageError(3, f"{what}: access denied by IAM", hint=IAM_HINT)
    if code in ("RepositoryNotFoundException", "ImageNotFoundException", "LayersNotFoundException"):
        return CatalogImageError(4, f"{what}: {code}")
    if name in ("EndpointConnectionError", "ConnectTimeoutError", "ReadTimeoutError", "SSLError", "URLError"):
        return CatalogImageError(7, f"{what}: cannot reach the AWS endpoint ({name})")
    return CatalogImageError(5, f"{what}: {code}")


def https_fetch(url: str, limit: int) -> bytes:
    """GET a pre-signed blob URL from ECR (HTTPS with certificate verification; never printed)."""
    if not url.startswith("https://"):
        raise CatalogImageError(5, "ECR returned a download URL that is not HTTPS")
    request = urllib.request.Request(url, headers={"User-Agent": "pai-edh-catalog"})
    try:
        with urllib.request.urlopen(request, timeout=120, context=ssl.create_default_context()) as response:
            data = response.read(limit + 1)
    except OSError as exc:
        raise CatalogImageError(7, f"cannot download an image blob from ECR ({type(exc).__name__})") from None
    if len(data) > limit:
        raise CatalogImageError(5, "an image configuration is larger than expected")
    return data


@dataclass
class Image:
    """One single-platform image in ECR."""

    repository: str
    digest: str                  # the manifest's digest (the platform manifest under a manifest list)
    media_type: str
    manifest: dict
    config: dict
    config_bytes: bytes
    index_digest: str | None = None

    @property
    def labels(self) -> dict:
        inner = self.config.get("config") if isinstance(self.config.get("config"), dict) else {}
        labels = inner.get("Labels")
        return dict(labels) if isinstance(labels, dict) else {}

    @property
    def contract(self) -> str:
        return "v1" if self.labels.get(LABEL_CONTRACT) == "v1" else "none"

    @property
    def features(self) -> list:
        return sorted(f"{k[len(FEATURE_PREFIX):]}={v}" for k, v in self.labels.items()
                      if k.startswith(FEATURE_PREFIX) and len(k) > len(FEATURE_PREFIX))

    @property
    def platform(self) -> str:
        return f"{self.config.get('os') or '?'}/{self.config.get('architecture') or '?'}"


class Registry:
    """The ECR calls of this command, on one boto3 ECR client (a fake in the tests)."""

    def __init__(self, ecr, fetch: Callable[[str, int], bytes] = https_fetch):
        self.ecr = ecr
        self.fetch = fetch
        self._tags: dict = {}

    def repository(self, name: str) -> dict:
        try:
            found = self.ecr.describe_repositories(repositoryNames=[name]).get("repositories") or []
        except Exception as exc:  # noqa: BLE001 - botocore errors are classified by their code
            error = aws_error(exc, f"looking up the repository {name}")
            if error.code == 4:
                error = CatalogImageError(4, f"the repository {name} does not exist in this account and Region",
                                          hint="Build and push the image first (its buildspec in containers/), or "
                                               "name the repository that exists with --repository KEY=REPO.")
            raise error from None
        if not found:
            raise CatalogImageError(4, f"the repository {name} does not exist in this account and Region")
        return found[0]

    def tags(self, repository: str) -> dict:
        """tag -> (digest, pushed at, media type) for every tagged image of the repository."""
        if repository in self._tags:
            return self._tags[repository]
        tags: dict = {}
        token = None
        while True:
            kwargs = {"repositoryName": repository, "filter": {"tagStatus": "TAGGED"}, "maxResults": 1000}
            if token:
                kwargs["nextToken"] = token
            try:
                answer = self.ecr.describe_images(**kwargs)
            except Exception as exc:  # noqa: BLE001
                raise aws_error(exc, f"listing the images of {repository}") from None
            for detail in answer.get("imageDetails") or []:
                pushed = detail.get("imagePushedAt")
                stamp = pushed.timestamp() if isinstance(pushed, datetime) else float(pushed or 0)
                for tag in detail.get("imageTags") or []:
                    tags[tag] = (detail.get("imageDigest"), stamp, detail.get("imageManifestMediaType"))
            token = answer.get("nextToken")
            if not token:
                break
        self._tags[repository] = tags
        return tags

    def forget(self, repository: str) -> None:
        self._tags.pop(repository, None)

    def _manifest(self, repository: str, image_id: Mapping) -> tuple:
        try:
            answer = self.ecr.batch_get_image(repositoryName=repository, imageIds=[dict(image_id)],
                                              acceptedMediaTypes=ACCEPTED_MEDIA_TYPES)
        except Exception as exc:  # noqa: BLE001
            raise aws_error(exc, f"reading {repository}") from None
        images = answer.get("images") or []
        if not images:
            failure = (answer.get("failures") or [{}])[0]
            ref = image_id.get("imageTag") or image_id.get("imageDigest")
            reason = failure.get("failureCode") or "not found"
            raise CatalogImageError(4, f"{repository}:{ref} is not in ECR ({reason})")
        image = images[0]
        text = str(image.get("imageManifest") or "")
        digest = str((image.get("imageId") or {}).get("imageDigest") or "")
        if not DIGEST_RE.match(digest) or _sha256(text.encode("utf-8")) != digest:
            raise CatalogImageError(5, f"the manifest of {repository} does not match its digest {_short(digest)}",
                                    hint="Use --builder podman or docker for this image.")
        try:
            manifest = json.loads(text)
        except ValueError:
            raise CatalogImageError(5, f"the manifest of {repository} is not JSON") from None
        media = str(image.get("imageManifestMediaType") or manifest.get("mediaType") or "")
        if not media:
            media = OCI_INDEX if "manifests" in manifest else OCI_MANIFEST
        return digest, media, manifest

    def blob(self, repository: str, digest: str, limit: int = CONFIG_LIMIT) -> bytes:
        try:
            url = self.ecr.get_download_url_for_layer(repositoryName=repository, layerDigest=digest)["downloadUrl"]
        except Exception as exc:  # noqa: BLE001
            raise aws_error(exc, f"downloading a blob of {repository}") from None
        data = self.fetch(str(url), limit)
        if _sha256(data) != digest:
            raise CatalogImageError(5, f"a blob of {repository} does not match its digest {_short(digest)}")
        return data

    def image(self, repository: str, *, tag: str | None = None, digest: str | None = None) -> Image:
        """The linux/amd64 image that the tag or digest names (a manifest list selects linux/amd64)."""
        found, media, manifest = self._manifest(repository, {"imageTag": tag} if tag else {"imageDigest": digest})
        index_digest = None
        if media in MANIFEST_LISTS:
            index_digest = found
            choices = [m for m in manifest.get("manifests") or []
                       if (m.get("platform") or {}).get("os") == "linux"
                       and (m.get("platform") or {}).get("architecture") == "amd64"]
            if not choices:
                raise CatalogImageError(2, f"{repository}:{tag or digest} has no linux/amd64 image",
                                        hint="Catalog images run on x86_64 GPU instances.")
            found, media, manifest = self._manifest(repository, {"imageDigest": choices[0]["digest"]})
        if media not in IMAGE_MANIFESTS:
            raise CatalogImageError(2, f"{repository}:{tag or digest} has the unsupported manifest type {media}",
                                    hint="Push the image as Docker v2 schema 2 or OCI.")
        descriptor = manifest.get("config") or {}
        config_digest = str(descriptor.get("digest") or "")
        if not DIGEST_RE.match(config_digest):
            raise CatalogImageError(5, f"the manifest of {repository} has no image configuration")
        config_bytes = self.blob(repository, config_digest)
        try:
            config = json.loads(config_bytes)
        except ValueError:
            raise CatalogImageError(5, f"the image configuration of {repository} is not JSON") from None
        if not isinstance(config, dict):
            raise CatalogImageError(5, f"the image configuration of {repository} is not an object")
        return Image(repository, found, media, manifest, config, config_bytes, index_digest)

    def exists(self, repository: str, digest: str) -> bool:
        try:
            answer = self.ecr.batch_get_image(repositoryName=repository, imageIds=[{"imageDigest": digest}],
                                              acceptedMediaTypes=ACCEPTED_MEDIA_TYPES)
        except Exception:  # noqa: BLE001
            return False
        return bool(answer.get("images"))

    def tag_digest(self, repository: str, tag: str) -> str | None:
        """The digest that the tag names right now (one read, no cache), or None."""
        try:
            answer = self.ecr.batch_get_image(repositoryName=repository, imageIds=[{"imageTag": tag}],
                                              acceptedMediaTypes=ACCEPTED_MEDIA_TYPES)
        except Exception as exc:  # noqa: BLE001
            if _error_code(exc) in ("ImageNotFoundException",):
                return None
            raise aws_error(exc, f"reading {repository}:{tag}") from None
        images = answer.get("images") or []
        return str((images[0].get("imageId") or {}).get("imageDigest")) if images else None

    def ensure_blob(self, repository: str, digest: str, data: bytes) -> str:
        """Uploads a blob unless ECR has it already: ``present`` or ``uploaded``."""
        try:
            answer = self.ecr.batch_check_layer_availability(repositoryName=repository, layerDigests=[digest])
        except Exception as exc:  # noqa: BLE001
            raise aws_error(exc, f"checking the blobs of {repository}") from None
        for layer in answer.get("layers") or []:
            if layer.get("layerDigest") == digest and layer.get("layerAvailability") == "AVAILABLE":
                return "present"
        try:
            started = self.ecr.initiate_layer_upload(repositoryName=repository)
            upload, size = started["uploadId"], max(1, int(started.get("partSize") or len(data)))
            first = 0
            while first < len(data):
                part = data[first:first + size]
                self.ecr.upload_layer_part(repositoryName=repository, uploadId=upload, partFirstByte=first,
                                           partLastByte=first + len(part) - 1, layerPartBlob=part)
                first += len(part)
            self.ecr.complete_layer_upload(repositoryName=repository, uploadId=upload, layerDigests=[digest])
        except Exception as exc:  # noqa: BLE001
            if _error_code(exc) == "LayerAlreadyExistsException":
                return "present"
            raise aws_error(exc, f"uploading a blob to {repository}") from None
        return "uploaded"

    def put_manifest(self, repository: str, tag: str, media_type: str, manifest: bytes) -> str:
        """Puts the manifest under a tag that must not exist yet (never moves a tag); returns its digest."""
        digest = _sha256(manifest)
        current = self.tag_digest(repository, tag)
        if current is not None and current != digest:
            raise CatalogImageError(8, f"{repository}:{tag} already names another image ({_short(current)}); "
                                       "nothing was pushed: the builder never moves a tag")
        if current is None:
            try:
                self.ecr.put_image(repositoryName=repository, imageManifest=manifest.decode("utf-8"),
                                   imageManifestMediaType=media_type, imageTag=tag, imageDigest=digest)
            except Exception as exc:  # noqa: BLE001
                code = _error_code(exc)
                if code == "ImageAlreadyExistsException":
                    pass
                elif code == "ImageTagAlreadyExistsException":
                    raise CatalogImageError(8, f"{repository}:{tag} already exists (an immutable tag); nothing was "
                                               "pushed") from None
                else:
                    raise aws_error(exc, f"putting {repository}:{tag}") from None
        self.forget(repository)
        if self.tag_digest(repository, tag) != digest:
            raise CatalogImageError(5, f"{repository}:{tag} does not name the pushed image after the push")
        return digest

    def count_rules(self, repository: str) -> tuple:
        """``(rules, error)``: the count-based lifecycle rules of the repository (they can expire pinned digests)."""
        try:
            text = self.ecr.get_lifecycle_policy(repositoryName=repository).get("lifecyclePolicyText") or "{}"
        except Exception as exc:  # noqa: BLE001
            code = _error_code(exc)
            if code == "LifecyclePolicyNotFoundException":
                return [], None
            return [], code
        try:
            rules = (json.loads(text) or {}).get("rules") or []
        except ValueError:
            return [], "unreadable policy"
        found = []
        for rule in rules:
            selection = rule.get("selection") or {}
            if selection.get("countType") == "imageCountMoreThan":
                found.append(f"rule {rule.get('rulePriority')}: keep {selection.get('countNumber')} "
                             f"{selection.get('tagStatus') or 'any'} images")
        return found, None


# ----------------------------------------------------------------------------------------------- processing

@dataclass
class Result:
    """What happened to one image key."""

    key: str
    entries: list
    repository: str
    action: str = "failed"           # built, reused, found, kept, base, would-build, failed
    registry: str | None = None
    base_tag: str | None = None
    base_digest: str | None = None
    contract: str | None = None
    features: list = field(default_factory=list)
    tag: str | None = None
    digest: str | None = None
    platform: str = PLATFORM
    note: str | None = None
    error: CatalogImageError | None = None
    lock: dict | None = None         # the image-lock value, when this run decided one

    def view(self) -> dict:
        data = {"key": self.key, "entries": self.entries, "repository": self.repository, "action": self.action,
                "base_tag": self.base_tag, "base_digest": self.base_digest, "contract": self.contract,
                "features": self.features, "tag": self.tag, "digest": self.digest, "note": self.note}
        if self.lock:
            data["uri"] = self.lock["uri"]
        if self.error is not None:
            data["error"] = {"exit": self.error.code, "message": self.error.message, "hint": self.error.hint}
        return data


@dataclass
class Context:
    registry: Registry
    files: LayerFiles
    build: bool
    builder: str
    dry_run: bool
    region: str
    previous: dict
    now: str
    runtime_build: Callable | None = None     # (key, image, ...) -> digest, for podman and docker
    warnings: list = field(default_factory=list)


def _lock_value(registry_host: str, repository: str, digest: str, tag: str, base: Image, base_tag: str,
                contract: str, features: list, now: str) -> dict:
    return {"uri": f"{registry_host}/{repository}@{digest}", "tag": tag,
            "base_uri": f"{registry_host}/{repository}@{base.digest}", "base_tag": base_tag,
            "contract": contract, "features": features, "platform": PLATFORM, "resolved_at": now}


def resolve_base_tag(item: ImageKey, tags: Mapping) -> str:
    if item.tag:
        if item.tag not in tags:
            raise CatalogImageError(4, f"{item.repository}:{item.tag} is not in ECR",
                                    hint="Build and push the image first (its buildspec in containers/), or pin "
                                         "another tag with --tag KEY=TAG.")
        return item.tag
    try:
        pattern = re.compile(str(item.tag_pattern))
    except re.error as exc:
        raise _usage(f"image key {item.key} has an invalid tag pattern: {exc}") from None
    matches = [(stamp, tag) for tag, (_digest, stamp, _media) in tags.items()
               if f"-{TAG_MARK}-" not in tag and pattern.fullmatch(tag)]
    if not matches:
        raise CatalogImageError(4, f"no tag of {item.repository} matches {item.tag_pattern}",
                                hint="Build and push the image first (its buildspec in containers/), or pin a tag "
                                     "with --tag KEY=TAG.")
    tag = max(matches)[1]
    check_base_tag(tag)
    return tag


def process_key(ctx: Context, item: ImageKey) -> Result:
    result = Result(item.key, list(item.entries), item.repository)
    registry = ctx.registry
    repo = registry.repository(item.repository)
    uri = str(repo.get("repositoryUri") or "")
    host = uri.split("/", 1)[0]
    match = ECR_HOST_RE.match(host)
    if not match or uri != f"{host}/{item.repository}":
        raise CatalogImageError(5, f"unexpected repository URI for {item.repository}")
    if match.group("region") != ctx.region or (repo.get("registryId") and repo["registryId"] != match.group("account")):
        raise CatalogImageError(2, f"the repository {item.repository} is not in this account and Region "
                                   f"({ctx.region})")
    result.registry = host
    tags = registry.tags(item.repository)
    base_tag = resolve_base_tag(item, tags)
    base = registry.image(item.repository, tag=base_tag)
    if base.platform != PLATFORM:
        raise CatalogImageError(2, f"{item.repository}:{base_tag} is {base.platform}, not {PLATFORM}",
                                hint="Catalog images run on x86_64 GPU instances.")
    result.base_tag, result.base_digest = base_tag, base.digest
    result.features = base.features
    if not item.wants_contract or base.contract == "v1":
        result.action, result.contract, result.tag, result.digest = "base", base.contract, base_tag, base.digest
        result.note = ("the image carries the run contract itself" if base.contract == "v1"
                       else "the entries run the image as it is (contract none)")
        result.lock = _lock_value(host, item.repository, base.digest, base_tag, base, base_tag, base.contract,
                                  base.features, ctx.now)
        return result
    build = ctx.files.build_id(item.python)
    target = target_tag(base_tag, build, base.digest)
    result.tag = target
    if target in tags:
        layered = registry.image(item.repository, tag=target)
        _check_layered(item.repository, target, layered, base.digest)
        result.action, result.contract, result.digest = "reused", "v1", layered.digest
        result.features = layered.features
        result.note = "the layered tag exists for this base image and run contract"
        result.lock = _lock_value(host, item.repository, layered.digest, target, base, base_tag, "v1",
                                  layered.features, ctx.now)
        return result
    if ctx.build:
        if ctx.dry_run:
            result.action, result.contract = "would-build", "v1"
            result.note = f"--build would push {target} ({ctx.builder} builder)"
            return result
        if ctx.builder == "registry":
            digest = append_layer(registry, item, base, base_tag, build, target, ctx.files)
        else:
            digest = ctx.runtime_build(item, base, base_tag, build, target, host)
        layered = registry.image(item.repository, tag=target)
        _check_layered(item.repository, target, layered, base.digest)
        result.action, result.contract, result.digest = "built", "v1", digest
        result.features = layered.features
        result.note = f"pushed with the {ctx.builder} builder"
        result.lock = _lock_value(host, item.repository, digest, target, base, base_tag, "v1", layered.features,
                                  ctx.now)
        return result
    return _without_build(ctx, item, result, base, base_tag, host, tags)


def _check_layered(repository: str, tag: str, image: Image, base_digest: str) -> None:
    labels = image.labels
    if labels.get(LABEL_CONTRACT) != "v1" or labels.get(LABEL_BASE_DIGEST) != base_digest:
        raise CatalogImageError(8, f"{repository}:{tag} exists but holds another image (label {LABEL_BASE_DIGEST} "
                                   f"{labels.get(LABEL_BASE_DIGEST) or 'missing'}); nothing was pushed: the "
                                   "builder never moves a tag",
                                hint="Find out who pushed it; a layered tag is only ever written by this command.")


def _without_build(ctx: Context, item: ImageKey, result: Result, base: Image, base_tag: str, host: str,
                   tags: Mapping) -> Result:
    """No --build and no layer for the current run contract: an older layer of this base image, else the previous
    lock's layered image when it still exists, else the base image as it is."""
    older = re.compile(re.escape(base_tag) + f"-{TAG_MARK}-[0-9a-f]{{8}}-" + base.digest[7:15] + "$")
    candidates = sorted(((stamp, tag) for tag, (_d, stamp, _m) in tags.items() if older.match(tag)), reverse=True)
    for _stamp, tag in candidates:
        layered = ctx.registry.image(item.repository, tag=tag)
        if layered.labels.get(LABEL_BASE_DIGEST) == base.digest and layered.contract == "v1":
            result.action, result.contract, result.tag, result.digest = "found", "v1", tag, layered.digest
            result.features = layered.features
            result.note = "an older run-contract build of this base image; --build layers the current one"
            result.lock = _lock_value(host, item.repository, layered.digest, tag, base, base_tag, "v1",
                                      layered.features, ctx.now)
            ctx.warnings.append(f"{item.key}: the lock uses an older run-contract build ({tag}); run with --build to "
                                "layer the current pai-run")
            return result
    previous = (ctx.previous.get(item.key) or {}) if isinstance(ctx.previous.get(item.key), dict) else {}
    old_uri = str(previous.get("uri") or "")
    if previous.get("contract") == "v1" and old_uri.startswith(f"{host}/{item.repository}@"):
        old_digest = old_uri.rsplit("@", 1)[1]
        if DIGEST_RE.match(old_digest) and ctx.registry.exists(item.repository, old_digest):
            result.action, result.contract, result.tag, result.digest = "kept", "v1", previous.get("tag"), old_digest
            result.features = list(previous.get("features") or [])
            result.note = "kept the previously layered image; the base image changed"
            ctx.warnings.append(f"{item.key}: {item.repository}:{base_tag} now names another base image "
                                f"({_short(base.digest)}) without a run-contract layer; the lock keeps the "
                                "previously layered image. Run with --build to layer the new base image.")
            return result
    result.action, result.contract, result.tag, result.digest = "base", base.contract, base_tag, base.digest
    result.note = "no run-contract layer yet: run with --build"
    result.lock = _lock_value(host, item.repository, base.digest, base_tag, base, base_tag, base.contract,
                              base.features, ctx.now)
    ctx.warnings.append(f"{item.key}: {item.repository}:{base_tag} has no run-contract layer yet; entries that need "
                        f"it stay undeployed and the others run without records. Run: pai edh admin catalog images "
                        f"{item.key} --build --write-lock")
    return result


def append_layer(registry: Registry, item: ImageKey, base: Image, base_tag: str, build: str, target: str,
                 files: LayerFiles) -> str:
    """The registry builder: one layer appended to the base manifest inside ECR. Returns the new digest."""
    layer, diff_id = build_layer(layer_files(files, item.python, base.config))
    config = layered_config(base.config, diff_id, layer_labels(build, base.digest, base_tag), build)
    manifest = layered_manifest(base.manifest, base.media_type, config, layer)
    registry.ensure_blob(item.repository, _sha256(layer), layer)
    registry.ensure_blob(item.repository, _sha256(config), config)
    return registry.put_manifest(item.repository, target, base.media_type, manifest)


# ----------------------------------------------------------------------------------------------- podman and docker

def runtime_builder(name: str, ecr, files: LayerFiles, environ: Mapping, runner=subprocess.run) -> Callable:
    """The podman or docker builder: renders the build folder, signs in with an owner-only temporary auth file,
    builds ``FROM <repository>@<base digest>`` for linux/amd64 and pushes the layered tag."""
    from pai.edh import cmd_container as containers

    try:
        runtime = containers.find_runtime(name, environ)
    except containers.ContainerError as err:
        raise CatalogImageError(err.code, err.message, err.hint) from None

    def build(item: ImageKey, base: Image, base_tag: str, build_id: str, target: str, host: str) -> str:
        from pai.edh.credentials import redact

        contents = layer_files(files, item.python, base.config)
        inner = base.config.get("config") if isinstance(base.config.get("config"), dict) else {}
        containerfile = render_containerfile(files.containerfile, f"{host}/{item.repository}@{base.digest}",
                                             layer_labels(build_id, base.digest, base_tag), inner.get("Cmd"))
        reference = f"{host}/{item.repository}:{target}"
        registry = Registry(ecr)
        if registry.tag_digest(item.repository, target) is not None:
            raise CatalogImageError(8, f"{reference} appeared while building; nothing was pushed: the builder never "
                                       "moves a tag")
        folder = Path(tempfile.mkdtemp(prefix="pai-job-layer-"))
        try:
            for path, (mode, data) in contents.items():
                local = folder / path.rsplit("/", 1)[-1]
                local.write_bytes(data)
                local.chmod(mode)
            (folder / CONTAINERFILE).write_bytes(containerfile)
            try:
                auth = containers.ecr_authorization(ecr)
            except containers.ContainerError as err:
                raise CatalogImageError(err.code, err.message, err.hint) from None
            with containers.registry_auth_file(auth, environ) as authfile:
                if runtime.name == "podman":
                    steps = [("build", [runtime.path, "build", "--authfile", str(authfile), "--format", "docker",
                                        "--platform", PLATFORM, "--file", str(folder / CONTAINERFILE),
                                        "--tag", reference, str(folder)]),
                             ("push", [runtime.path, "push", "--authfile", str(authfile), reference])]
                else:
                    steps = [("build", [runtime.path, "--config", str(authfile.parent), "build", "--platform",
                                        PLATFORM, "--file", str(folder / CONTAINERFILE), "--tag", reference,
                                        str(folder)]),
                             ("push", [runtime.path, "--config", str(authfile.parent), "push", reference])]
                for step, argv in steps:
                    try:
                        out = runner(argv, env=containers.runtime_env(environ), capture_output=True, text=True)
                    except OSError as exc:
                        raise CatalogImageError(2, f"cannot run {runtime.path}: {exc.strerror or exc}") from None
                    if out.returncode != 0:
                        tail = " | ".join((out.stderr or out.stdout or "").strip().splitlines()[-3:])
                        raise CatalogImageError(5, f"{runtime.name} {step} failed with exit code {out.returncode}"
                                                   + (f": {redact(tail)}" if tail else ""))
        finally:
            shutil.rmtree(folder, ignore_errors=True)
        digest = registry.tag_digest(item.repository, target)
        if not digest:
            raise CatalogImageError(5, f"{reference} is not in ECR after the push")
        return digest

    return build


# ----------------------------------------------------------------------------------------------- the image lock

def read_image_lock(path: Path) -> tuple:
    """``(catalog_images, warning)`` of an existing image lock (empty when there is none)."""
    if not path.is_file():
        return {}, None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {}, f"the previous image lock {path} is not readable ({type(exc).__name__}); it is replaced"
    images = data.get("catalog_images") if isinstance(data, dict) else None
    return (dict(images) if isinstance(images, dict) else {}), None


def write_image_lock(path: Path, images: Mapping) -> None:
    text = json.dumps({"catalog_images": {k: images[k] for k in sorted(images)}}, indent=2, sort_keys=True) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".catalog-images-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.chmod(temporary, 0o644)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def git_ignored(path: Path, runner=subprocess.run) -> bool | None:
    """True or False when ``path`` is inside a git work tree, None when git cannot tell."""
    try:
        out = runner(["git", "-C", str(path.parent), "check-ignore", "-q", "--", path.name], capture_output=True,
                     text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return {0: True, 1: False}.get(out.returncode)


# ----------------------------------------------------------------------------------------------- the command

def _repo_root(obj: Mapping) -> Path:
    if obj.get("repo_root"):
        return Path(obj["repo_root"])
    try:
        from pai import config as pai_config  # raises FileNotFoundError outside a repository checkout
    except FileNotFoundError:
        raise _usage("run this command in a checkout of the PAI repository (it reads the catalog lock and the "
                     "job layer from it)") from None
    return Path(pai_config.REPO_ROOT)


def _configured_lock(root: Path, obj: Mapping) -> Path:
    configured = obj.get("catalog_lock")
    if configured is None:
        try:
            from pai import config as pai_config

            configured = pai_config.get("edh.catalog.lock")
        except (FileNotFoundError, ValueError):
            configured = None
    if isinstance(configured, str) and configured.strip():
        path = Path(configured.strip()).expanduser()
        return path if path.is_absolute() else root / path
    return root / DEFAULT_LOCK


def _session(obj: Mapping, region: str | None):
    if obj.get("aws_session") is not None:
        return obj["aws_session"]
    try:
        import boto3  # lazy: keeps `pai --help` fast
    except ImportError:
        raise _usage("the AWS SDK for Python (boto3) is not installed") from None
    profile = None
    configured = None
    try:
        from pai.edh.config import load_settings

        settings = load_settings()
        profile, configured = settings.aws_profile, settings.region
    except Exception:  # noqa: BLE001 - this command needs no EDH settings
        pass
    try:
        return boto3.session.Session(profile_name=profile or None, region_name=region or configured or None)
    except Exception as exc:  # noqa: BLE001 - botocore's ProfileNotFound
        raise aws_error(exc, "opening the AWS session") from None


def _emit(json_mode: bool, data: Mapping, lines: Sequence[str], warnings: Sequence[str], errors: Sequence[Result],
          code: int) -> None:
    from pai.edh.credentials import redact
    from pai.edh.output import EXIT_NAMES, emit

    if json_mode:
        error = None
        if code:
            first = errors[0].error if errors else None
            error = {"code": EXIT_NAMES.get(code, "edh-error"), "exit": code,
                     "message": first.message if first else "failed", "hint": first.hint if first else None}
        emit(data, "json", command="admin.catalog.images", warnings=list(warnings), error=error,
             ok=code == 0)
        return
    for line in lines:
        click.echo(redact(line))
    for warning in warnings:
        click.secho(f"warning: {redact(warning)}", fg="yellow", err=True)
    for result in errors:
        click.secho(f"error: {result.key}: {redact(result.error.message)}", fg="red", err=True)
        if result.error.hint:
            click.echo(redact(result.error.hint), err=True)


def _fail(json_mode: bool, err: CatalogImageError) -> int:
    from pai.edh.credentials import redact
    from pai.edh.output import EXIT_NAMES, emit

    if json_mode:
        emit(None, "json", command="admin.catalog.images", ok=False,
             error={"code": EXIT_NAMES.get(err.code, "edh-error"), "exit": err.code, "message": err.message,
                    "hint": err.hint})
    else:
        click.secho(f"error: {redact(err.message)}", fg="red", err=True)
        if err.hint:
            click.echo(redact(err.hint), err=True)
    return err.code


def _table(results: Sequence[Result]) -> list:
    rows = [("KEY", "ENTRIES", "BASE", "CONTRACT", "ACTION", "IMAGE")]
    for r in results:
        image = f"{r.repository}:{r.tag}" if r.tag else "-"
        if r.digest:
            image += f" ({r.digest[:19]})"
        rows.append((r.key, ", ".join(r.entries) or "-", f"{r.base_tag or '-'}", r.contract or "-", r.action, image))
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    return ["  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip() for row in rows]


def run_images(obj: Mapping, ids: Sequence[str], build: bool, builder: str, write_lock: str | None,
               repositories: Sequence[str], tags: Sequence[str], project_name: str, region: str | None,
               lock_file: str | None, dry_run: bool, json_mode: bool) -> int:
    environ = obj.get("environ") or os.environ
    try:
        if not PROJECT_RE.match(project_name or ""):
            raise _usage(f"invalid --project-name {project_name!r}")
        if region and not REGION_RE.match(region):
            raise _usage(f"invalid AWS Region {region!r}")
        if write_lock and not write_lock.endswith(".json"):
            raise _usage(f"--write-lock FILE must end in .json, got {write_lock!r}",
                         hint="Put entry ids and image keys before --write-lock, or name a .json file.")
        repository_pairs = parse_pairs(repositories, "--repository", _check_repository)
        tag_pairs = parse_pairs(tags, "--tag", check_base_tag)
        root = _repo_root(obj)
        lock_path = Path(lock_file).expanduser() if lock_file else _configured_lock(root, obj)
        lock = load_catalog_lock(lock_path)
        keys = select_keys(lock, ids, project_name, repository_pairs, tag_pairs)
        if not keys:
            raise _usage("no catalog entry is selected (none is on by default)",
                         hint="Name entry ids or image keys: pai edh admin catalog images <id>...")
        files = read_layer_files(root / JOB_LAYER)
        image_lock_path = None
        if write_lock is not None:
            image_lock_path = Path(write_lock).expanduser() if write_lock else root / DEFAULT_IMAGE_LOCK
        previous, previous_warning = read_image_lock(image_lock_path or root / DEFAULT_IMAGE_LOCK)
        session = _session(obj, region)
        region_name = getattr(session, "region_name", None)
        if not region_name:
            raise _usage("cannot tell the AWS Region of the PAI registry",
                         hint="Pass --region <region>, set edh.region (`pai edh init`) or AWS_DEFAULT_REGION.")
        try:
            ecr = session.client("ecr", region_name=region_name)
        except Exception as exc:  # noqa: BLE001
            raise aws_error(exc, "opening the ECR client") from None
        registry = Registry(ecr, obj.get("fetch") or https_fetch)
        ctx = Context(registry=registry, files=files, build=build, builder=builder, dry_run=dry_run,
                      region=region_name, previous=previous, now=obj.get("now") or _utc())
        if previous_warning:
            ctx.warnings.append(previous_warning)
        if build and builder != "registry" and not dry_run:
            ctx.runtime_build = runtime_builder(builder, ecr, files, environ, obj.get("runner") or subprocess.run)
    except CatalogImageError as err:
        return _fail(json_mode, err)

    results = []
    for item in keys:
        try:
            results.append(process_key(ctx, item))
        except CatalogImageError as err:
            failed = Result(item.key, list(item.entries), item.repository, error=err)
            results.append(failed)
    _post_checks(ctx, keys, results)

    merged = dict(previous)
    changes = []
    for r in results:
        old = previous.get(r.key) if isinstance(previous.get(r.key), dict) else None
        if r.lock is not None:
            merged[r.key] = r.lock
            if old is None or old.get("uri") != r.lock["uri"]:
                changes.append({"key": r.key, "from": (old or {}).get("uri"), "to": r.lock["uri"]})
        elif r.error is not None and old is not None:
            r.note = "kept its previous image-lock value"
    written = False
    if image_lock_path is not None and not dry_run:
        try:
            write_image_lock(image_lock_path, merged)
            written = True
        except OSError as exc:
            results.append(Result("image-lock", [], "-", error=CatalogImageError(
                2, f"cannot write {image_lock_path}: {exc.strerror or exc}")))
        if written:
            ignored = git_ignored(image_lock_path, obj.get("git_runner") or subprocess.run)
            if ignored is False:
                ctx.warnings.append(f"{image_lock_path} is not git-ignored: never commit it (it names your account's "
                                    "registry); add it to .gitignore")
    errors = [r for r in results if r.error is not None]
    code = errors[0].error.code if errors else 0
    data = {"catalog_lock": str(lock_path), "image_lock": str(image_lock_path) if image_lock_path else None,
            "written": written, "dry_run": dry_run, "build": build, "builder": builder, "region": region_name,
            "images": [r.view() for r in results if r.key != "image-lock"], "changes": changes}
    lines = _table([r for r in results if r.key != "image-lock"])
    if changes:
        lines.append("Changes against the previous image lock:")
        lines += [f"  {c['key']}: {_short(_digest_of(c['from']))} -> {_short(_digest_of(c['to']))}" for c in changes]
    if image_lock_path is not None:
        state = "written" if written else ("dry run, not written" if dry_run else "not written")
        lines.append(f"Image lock: {image_lock_path} ({state})")
        if written:
            lines.append("Next: terraform -chdir=edh-on-aws/infra apply")
    elif not dry_run:
        lines.append("Nothing written. Add --write-lock to write the image lock that edh-on-aws/infra reads.")
    _emit(json_mode, data, lines, ctx.warnings, errors, code)
    return code


def _digest_of(uri: str | None) -> str | None:
    return uri.rsplit("@", 1)[1] if uri and "@" in uri else None


def _post_checks(ctx: Context, keys: Sequence[ImageKey], results: Sequence[Result]) -> None:
    """Warnings: features and contracts that entries need, lifecycle rules, pattern tags that moved."""
    by_key = {r.key: r for r in results}
    seen_repositories = set()
    for item in keys:
        result = by_key.get(item.key)
        if result is None or result.error is not None or result.action == "would-build":
            continue
        for entry, needed in sorted(item.needs_features.items()):
            missing = sorted(set(needed) - set(result.features))
            if missing:
                ctx.warnings.append(f"{entry} needs the image feature {', '.join(missing)}; the locked {item.key} "
                                    "image lacks it, so the entry stays undeployed until the image has it")
        if result.contract != "v1":
            for entry in item.needs_contract:
                ctx.warnings.append(f"{entry} needs the run contract and the locked {item.key} image has none: it "
                                    f"stays undeployed. Run: pai edh admin catalog images {item.key} --build "
                                    "--write-lock")
        old = ctx.previous.get(item.key) if isinstance(ctx.previous.get(item.key), dict) else {}
        if item.tag_pattern and old.get("base_tag") and result.base_tag and old["base_tag"] != result.base_tag:
            ctx.warnings.append(f"{item.key}: the newest tag that matches {item.tag_pattern} is now {result.base_tag} "
                                f"(the previous lock had {old['base_tag']}); review that image before terraform apply")
        if item.repository in seen_repositories:
            continue
        seen_repositories.add(item.repository)
        rules, error = ctx.registry.count_rules(item.repository)
        if error:
            ctx.warnings.append(f"cannot read the lifecycle policy of {item.repository} ({error}); make sure no rule "
                                "can expire a pinned image")
        if rules:
            ctx.warnings.append(f"{item.repository} has a count-based lifecycle rule ({'; '.join(rules)}): it can "
                                "expire a digest that a job definition pins, and jobs then fail at the image pull. "
                                f"Widen the rule or exclude the catalog's tags ({README}).")


@click.command(name="images")
@click.argument("ids", nargs=-1, metavar="[ID]...")
@click.option("--build", is_flag=True, default=False,
              help="Append the run-contract layer where the entries want it (pushes new tags; never moves one).")
@click.option("--builder", type=click.Choice(["registry", "podman", "docker"]), default="registry", show_default=True,
              help="registry: append the layer inside ECR, no pull. podman or docker: build FROM the base image.")
@click.option("--write-lock", "write_lock", is_flag=False, flag_value="", default=None, metavar="[FILE]",
              help=f"Write the image lock (default {DEFAULT_IMAGE_LOCK}; git-ignored, never commit it).")
@click.option("--repository", "repositories", multiple=True, metavar="KEY=REPO",
              help="Use this ECR repository for an image key (for example physical-ai/groot-training).")
@click.option("--tag", "tags", multiple=True, metavar="KEY=TAG", help="Use this base tag for an image key.")
@click.option("--project-name", default=DEFAULT_PROJECT, show_default=True,
              help="PAI project name: {project} in the catalog's repositories (Terraform project_name).")
@click.option("--region", default=None,
              help="AWS Region of the registry (default: edh.region, AWS_DEFAULT_REGION, aws.region, the profile's).")
@click.option("--lock", "lock_file", default=None, metavar="FILE",
              help=f"Catalog lock (default: edh.catalog.lock, else {DEFAULT_LOCK}).")
@click.option("--dry-run", is_flag=True, default=False, help="Read only: push nothing and write no file.")
@click.option("--json", "as_json", is_flag=True, default=False, help="Print one JSON document (envelope pai.edh/v1).")
@click.pass_context
def images_cmd(ctx, ids, build, builder, write_lock, repositories, tags, project_name, region, lock_file, dry_run,
               as_json):
    """Lock the catalog's images and layer the run contract onto them (PAI administrator, AWS credentials).

    For each image key that the entries use (default: the entries on by default; or the given entry ids or image
    keys) it finds the base image in this account's Amazon ECR: the catalog's tag, or the newest tag that matches
    its pattern. With --build it appends the run contract (pai-run) to the images whose entries want it, as
    <base tag>-pairun1-<build>-<base digest>. An existing layered tag is reused when it holds the same base image;
    a tag is never moved and no image is deleted. --write-lock writes the image lock that edh-on-aws/infra reads.

    \b
    Examples:
      pai edh admin catalog images                             what ECR holds now (read only)
      pai edh admin catalog images --build --write-lock        layer and lock, then terraform apply
      pai edh admin catalog images isaac-lab-ppo --build --write-lock
      pai edh admin catalog images --build --builder podman    the fallback builder (pulls the base image)
    """
    obj = ctx.obj if isinstance(ctx.obj, dict) else {}
    from pai.edh.output import resolve_format

    json_mode = resolve_format(bool(as_json or obj.get("json"))) == "json"
    code = run_images(obj, ids, build, builder, write_lock, repositories, tags, project_name, region, lock_file,
                      dry_run, json_mode)
    ctx.exit(code)


def register(group: click.Group) -> None:
    """Add `admin catalog images` to the `pai edh` group; the `admin` and `admin catalog` groups are shared with
    other modules (whichever registers first creates them)."""
    admin = group.commands.get("admin")
    if not isinstance(admin, click.Group):
        admin = click.Group(name="admin", help=ADMIN_HELP)
        group.add_command(admin)
    catalog = admin.commands.get("catalog")
    if not isinstance(catalog, click.Group):
        catalog = click.Group(name="catalog", help=CATALOG_HELP)
        admin.add_command(catalog)
    catalog.add_command(images_cmd)
