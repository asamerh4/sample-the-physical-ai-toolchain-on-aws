"""`pai edh container`: PAI images from Amazon ECR on EDH desktops, with rootless Podman (Docker as fallback).

The commands drive the container runtime of an EDH desktop: rootless Podman, or Docker when Podman is missing (or
``PAI_CONTAINER_RUNTIME=docker``). GPUs reach a container through the NVIDIA Container Toolkit's CDI specification
(``--device nvidia.com/gpu=all``): EDH installs and pins the NVIDIA driver, and the desktop generates the CDI
specification after it. EDH's default Ubuntu 24.04 stack has no container runtime; what a desktop needs is listed in
``edh-on-aws/containers/README.md``, and ``check`` reports what is missing. Only PAI's own images in Amazon ECR are
used; references to other registries are refused.

``login``
    Signs the runtime in to this account's ECR registry for 12 hours. The password goes to the runtime on stdin.
``pull``
    Resolves the tag to its digest in ECR, pulls exactly that digest and tags it locally. The ECR password is
    written into an owner-only temporary auth file that is removed right after the pull.
``run``
    Runs a command in a pulled PAI image, pinned to the local digest, with the GPUs through CDI, and exits with
    the container's exit code. ``--env NAME`` passes a variable by name; values that look like secrets are
    refused on the command line. ``--privileged`` is never used, no port is published, host network and IPC only
    on request.
``list``
    The PAI images in the runtime's local store.
``check``
    The desktop's container setup: runtime, rootless mode, storage on local disk, GPUs and CDI, AWS credentials.
``policy``
    The read-only ECR policy (``edh-on-aws/containers/ecr-pull-policy.json``) for EDH's desktop role, for review:
    PAI's Terraform creates it (``enable_desktop_containers``) and the one-time setup attaches it (step OP-I3).

AWS credentials come from the default chain: the caller's own sign-in (for example IAM Identity Center), or on an
EDH desktop the desktop's instance role, which can pull once the one-time setup attached the read-only ECR policy.
These commands do not use the EDH API or an EDH token. ``PAI_EDH_TOKEN`` never reaches a runtime or a container,
and AWS credential variables reach a container only when passed by name (``--env NAME``).
"""

from __future__ import annotations

import base64
import contextlib
import json
import math
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import urllib.request
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence
from urllib.parse import urlsplit

import click

ENV_RUNTIME = "PAI_CONTAINER_RUNTIME"
RUNTIMES = ("podman", "docker")
DEFAULT_PREFIX = "physical-ai"
POLICY_FILE = "ecr-pull-policy.json"
# The read-only ECR policy for EDH's desktop role. edh-on-aws/containers/ecr-pull-policy.json ships the same
# document for the one-time setup (a test keeps both equal), so `policy` also works without a repository checkout.
POLICY_TEMPLATE = {
    "Version": "2012-10-17",
    "Statement": [
        {"Sid": "EcrAuthorizationToken", "Effect": "Allow", "Action": "ecr:GetAuthorizationToken", "Resource": "*"},
        {"Sid": "PullPaiImages", "Effect": "Allow",
         "Action": ["ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"],
         "Resource": "arn:<partition>:ecr:<region>:<account-id>:repository/<repository-prefix>/*"},
    ],
}
CDI_GPU_ALL = "nvidia.com/gpu=all"
CDI_SPEC_DIRS = ("/etc/cdi", "/var/run/cdi")
X11_SOCKET_DIR = "/tmp/.X11-unix"
MOUNTS_FILE = "/proc/self/mounts"
# Never handed to a container runtime, and so never to a container: containers have no use for the EDH token.
NEVER_PASSED = ("PAI_EDH_TOKEN",)
# Not handed to the runtime either, unless passed by name (--env NAME): a runtime configured to copy its own
# environment into containers (Podman's env_host) would otherwise give every container the caller's AWS keys.
AWS_CREDENTIAL_VARS = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN",
                       "AWS_CONTAINER_AUTHORIZATION_TOKEN")
MACHINE_ROLE_METHODS = ("iam-role", "container-role", "ec2-credentials-file")
CREDENTIAL_LABELS = {"machine-role": "this machine's instance role", "caller": "your AWS credentials"}
# Rootless container storage on these breaks (overlay upper layers and user namespaces need a local file system).
NETWORK_FILESYSTEMS = frozenset({
    "nfs", "nfs4", "efs", "lustre", "cifs", "smb3", "smbfs", "9p", "ceph", "glusterfs", "gpfs", "beegfs",
    "fuse.sshfs", "fuse.s3fs", "fuse.goofys", "fuse.mountpoint-s3", "fuse.glusterfs",
})

NAME_RE = re.compile(r"^[a-z0-9]+(?:[._-][a-z0-9]+)*$")
TAG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$")
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
PREFIX_RE = re.compile(r"^[a-z0-9]+(?:[._-][a-z0-9]+)*(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)*$")
REGION_RE = re.compile(r"^[a-z]{2}(?:-[a-z]+)+-\d+$")
ACCOUNT_RE = re.compile(r"^\d{12}$")
ECR_HOST_RE = re.compile(r"^(?P<account>\d{12})\.dkr\.ecr\.(?P<region>[a-z0-9-]+)\.amazonaws\.com(?:\.cn)?$")
ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
SECRET_NAME_RE = re.compile(r"(?i)token|secret|passw|credential|api_?key|private_?key|access_?key|auth|cookie"
                            r"|(?:^|_)key(?:$|_)")
# Values that are credentials whatever their variable is called.
SECRET_VALUE_RE = re.compile(
    r"edh_[A-Za-z0-9!@#$%^&*_=+\-]{40,}"
    r"|\bhf_[A-Za-z0-9]{20,}"
    r"|\bgh[pousr]_[A-Za-z0-9]{30,}|\bgithub_pat_[A-Za-z0-9_]{20,}"
    r"|\bglpat-[A-Za-z0-9_-]{20,}"
    r"|\bxox[abprs]-[A-Za-z0-9-]{10,}"
    r"|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"
    r"|\bsk-[A-Za-z0-9_-]{20,}"
    r"|\bnvapi-[A-Za-z0-9_-]{20,}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r"|\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\."
)
TOKEN_CHARS_RE = re.compile(r"^[A-Za-z0-9+/=_-]+$")
CONTAINER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$")
USER_SPEC_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,31}(?::[A-Za-z0-9_][A-Za-z0-9_.-]{0,31})?$")
USERNS_RE = re.compile(r"^keep-id(?::uid=\d{1,10}(?:,gid=\d{1,10})?)?$")
SHM_RE = re.compile(r"^\d{1,6}[bkmg]?$")
CDI_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9.-]*/[a-z0-9][a-z0-9_.-]*=[A-Za-z0-9][A-Za-z0-9_.:-]*$")
MEDIA_TYPES = [
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.docker.distribution.manifest.v2+json",
]
IMDS = "http://169.254.169.254/latest"
README = "edh-on-aws/containers/README.md"
SETUP_HINT = (f"An EDH desktop needs rootless Podman (or Docker) and the NVIDIA Container Toolkit, which EDH's "
              f"default stack does not include: see 'What the desktop needs' in {README}.")
CDI_HINT = ("The NVIDIA CDI specification is generated at every boot, after EDH installed the driver (as root: "
            f"nvidia-ctk cdi generate --output=/var/run/cdi/nvidia.yaml); see {README}.")


class ContainerError(Exception):
    """A failure with its exit code (pai.edh.output codes) and an optional hint."""

    def __init__(self, code: int, message: str, hint: str | None = None):
        super().__init__(message)
        self.code, self.message, self.hint = code, message, hint


def _usage(message: str, hint: str | None = None) -> ContainerError:
    return ContainerError(2, message, hint)


def _tail(text: str | None, lines: int = 3) -> str:
    from pai.edh.credentials import redact

    return redact(" | ".join((text or "").strip().splitlines()[-lines:]))


# ----------------------------------------------------------------------------------------------- references

@dataclass(frozen=True)
class ImageRef:
    """A PAI image in ECR: ``name`` is the short name, ``repository`` the ECR repository (``<prefix>/<name>``)."""

    name: str
    repository: str
    tag: str | None = "latest"
    digest: str | None = None
    registry: str | None = None

    @property
    def label(self) -> str:
        return f"{self.name}@{self.digest}" if self.digest else f"{self.name}:{self.tag}"


def parse_image_ref(text: str, prefix: str = DEFAULT_PREFIX) -> ImageRef:
    """``NAME[:TAG]``, ``NAME@sha256:...``, ``<prefix>/NAME[:TAG]`` or the full ECR reference of a PAI repository."""
    if not PREFIX_RE.match(prefix or ""):
        raise _usage(f"invalid repository prefix {prefix!r}")
    raw = (text or "").strip()
    registry = None
    rest = raw
    if "/" in raw:
        host, _, tail = raw.partition("/")
        if ECR_HOST_RE.match(host):
            registry, rest = host, tail
        elif "." in host or ":" in host or host == "localhost":
            raise _usage(f"{raw!r} is not a PAI image in Amazon ECR",
                         hint="Only PAI images from this account's Amazon ECR are used here; run other images "
                              "with podman or docker directly.")
    digest = tag = None
    if "@" in rest:
        rest, digest = rest.split("@", 1)
        if not DIGEST_RE.match(digest):
            raise _usage(f"invalid digest {digest!r} (expected sha256:<64 hex>)")
    if ":" in rest:
        rest, tag = rest.rsplit(":", 1)
        if not TAG_RE.match(tag):
            raise _usage(f"invalid tag {tag!r}")
    if tag and digest:
        raise _usage(f"{raw!r} names a tag and a digest: use NAME:TAG or NAME@sha256:<digest>")
    if "/" in rest:
        if not rest.startswith(prefix + "/"):
            raise _usage(f"{raw!r} is outside the PAI repositories ({prefix}/...)",
                         hint="The read-only ECR policy allows only the PAI repositories.")
        name, repository = rest[len(prefix) + 1:], rest
    else:
        name, repository = rest, f"{prefix}/{rest}"
    if not NAME_RE.match(name):
        raise _usage(f"invalid image name {name!r} (lowercase letters, digits, '.', '_' and '-')")
    if tag is None and digest is None:
        tag = "latest"
    return ImageRef(name=name, repository=repository, tag=tag, digest=digest, registry=registry)


def _split_reference(text: str) -> tuple | None:
    """(host, path, tag, digest) of ``host/path[:tag]`` or ``host/path@sha256:...``; None without a host."""
    host, sep, rest = str(text or "").partition("/")
    if not sep or not rest:
        return None
    tag = digest = None
    if "@" in rest:
        rest, digest = rest.split("@", 1)
    elif ":" in rest:
        rest, tag = rest.rsplit(":", 1)
    return host, rest, tag, digest


# ----------------------------------------------------------------------------------------------- the machine

@dataclass(frozen=True)
class Runtime:
    name: str  # podman or docker
    path: str


def find_runtime(choice: str | None, environ: Mapping, which=shutil.which) -> Runtime:
    """Podman, else Docker; ``choice`` (``--runtime``) or ``PAI_CONTAINER_RUNTIME`` picks one explicitly."""
    wanted = str(choice or environ.get(ENV_RUNTIME) or "auto").strip().lower()
    if wanted not in ("auto",) + RUNTIMES:
        raise _usage(f"unknown container runtime {wanted!r} (podman or docker)",
                     hint=f"Unset {ENV_RUNTIME} or set it to podman or docker.")
    for name in RUNTIMES if wanted == "auto" else (wanted,):
        found = which(name, path=environ.get("PATH"))
        if found:
            return Runtime(name, found)
    missing = "neither podman nor docker is" if wanted == "auto" else f"{wanted} is not"
    raise _usage(f"{missing} installed on this machine", hint=SETUP_HINT)


def runtime_env(environ: Mapping, keep: Sequence = ()) -> dict:
    """The runtime's environment: the caller's, without the EDH token and without AWS credential variables
    (those only when ``keep`` names them, that is when the caller passes them into the container by name)."""
    return {str(k): str(v) for k, v in environ.items()
            if k not in NEVER_PASSED and (k not in AWS_CREDENTIAL_VARS or k in keep)}


def gpu_count(environ: Mapping, which=shutil.which, runner=subprocess.run) -> int:
    smi = which("nvidia-smi", path=environ.get("PATH"))
    if not smi:
        return 0
    try:
        out = runner([smi, "-L"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return 0
    if out.returncode != 0:
        return 0
    return sum(1 for line in (out.stdout or "").splitlines() if line.startswith("GPU "))


def _cdi_from_specs(spec_dirs: Sequence) -> set:
    """Device names from CDI specification files (JSON, or YAML read line by line: no YAML library needed)."""
    found = set()
    for folder in spec_dirs:
        try:
            files = sorted(Path(folder).iterdir())
        except OSError:
            continue
        for path in files:
            if path.suffix not in (".yaml", ".yml", ".json") or not path.is_file():
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace")[:4_000_000]
            except OSError:
                continue
            kind, names = None, []
            if path.suffix == ".json":
                try:
                    doc = json.loads(text)
                except ValueError:
                    continue
                kind = doc.get("kind") if isinstance(doc, dict) else None
                names = [d.get("name") for d in (doc.get("devices") or []) if isinstance(d, dict)] if kind else []
            else:
                # nvidia-ctk writes each device as "- containerEdits: ..." followed by "  name: <id>".
                match = re.search(r"(?m)^kind:\s*[\"']?([^\"'\s]+)", text)
                kind = match.group(1) if match else None
                names = re.findall(r"(?m)^\s*(?:-\s+)?name:\s*[\"']?([^\"'\s]+?)[\"']?\s*$", text)
            for name in names:
                device = f"{kind}={name}"
                if kind and name and CDI_NAME_RE.match(device):
                    found.add(device)
    return found


def cdi_devices(environ: Mapping, which=shutil.which, runner=subprocess.run,
                spec_dirs: Sequence = CDI_SPEC_DIRS) -> set:
    """The CDI device names on this machine (``nvidia-ctk cdi list``, else the specification files)."""
    ctk = which("nvidia-ctk", path=environ.get("PATH"))
    if ctk:
        try:
            out = runner([ctk, "cdi", "list"], capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            out = None
        if out is not None and out.returncode == 0:
            names = {line.strip() for line in (out.stdout or "").splitlines() if CDI_NAME_RE.match(line.strip())}
            if names:
                return names
    return _cdi_from_specs(spec_dirs)


def imds_region(timeout: float = 1.0) -> str | None:
    """The Region of this EC2 instance (IMDSv2), or None off EC2. Proxies are bypassed for the link-local call."""
    if not sys.platform.startswith("linux"):
        return None
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        req = urllib.request.Request(f"{IMDS}/api/token", method="PUT",
                                     headers={"X-aws-ec2-metadata-token-ttl-seconds": "60"})
        session = opener.open(req, timeout=timeout).read().decode()
        req = urllib.request.Request(f"{IMDS}/meta-data/placement/region",
                                     headers={"X-aws-ec2-metadata-token": session})
        region = opener.open(req, timeout=timeout).read().decode().strip()
    except (OSError, ValueError):
        return None
    return region if REGION_RE.match(region) else None


def filesystem_type(path: str, mounts_text: str) -> str | None:
    """The file system type of the mount that holds ``path``, from /proc/self/mounts text."""
    best, kind = "", None
    target = os.path.normpath(path)
    for line in mounts_text.splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        point = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), parts[1])
        point = os.path.normpath(point)
        inside = target == point or target.startswith(point.rstrip("/") + "/")
        if inside and len(point) >= len(best):
            best, kind = point, parts[2]
    return kind


# ----------------------------------------------------------------------------------------------- AWS and ECR

_NO_CREDENTIALS = ("NoCredentialsError", "PartialCredentialsError", "SSOTokenLoadError", "UnauthorizedSSOTokenError",
                   "TokenRetrievalError", "SSOError", "CredentialRetrievalError", "ProfileNotFound")
_BAD_CREDENTIALS = ("ExpiredToken", "ExpiredTokenException", "UnrecognizedClientException", "InvalidClientTokenId",
                    "InvalidSignatureException")


MACHINE_ROLE_HINT = ("On an EDH desktop without your own AWS sign-in, the desktop's instance role pulls once the "
                     "read-only ECR policy is attached to EDH's desktop role, a step of the one-time setup "
                     "(`pai edh container policy` renders it).")


def _denied_hint(source: str | None, prefix: str) -> str:
    if source == "machine-role":
        return ("This machine's instance role cannot pull the PAI images: the read-only ECR policy is not attached "
                "to EDH's desktop role. Attaching it is a step of the one-time setup (`pai edh container policy` "
                "renders it); or sign in to AWS with your own account.")
    return (f"Your AWS permissions need ecr:GetAuthorizationToken and read access to the repositories {prefix}/* "
            "(ecr:BatchGetImage, ecr:GetDownloadUrlForLayer, ecr:BatchCheckLayerAvailability).")


def _aws_error(exc: Exception, what: str, source: str | None = None, prefix: str = DEFAULT_PREFIX) -> ContainerError:
    name = type(exc).__name__
    code = str(((getattr(exc, "response", None) or {}).get("Error") or {}).get("Code") or name)
    if name == "NoRegionError":
        return _usage(f"{what}: no AWS Region is set", hint="Pass --region <region> or set AWS_REGION.")
    if name in _NO_CREDENTIALS or code in _BAD_CREDENTIALS:
        return ContainerError(3, f"{what}: no usable AWS credentials ({code})",
                              hint="Sign in to AWS again (for example `aws sso login`). " + MACHINE_ROLE_HINT)
    if code in ("AccessDenied", "AccessDeniedException"):
        return ContainerError(3, f"{what}: access denied by IAM", hint=_denied_hint(source, prefix))
    if code in ("RepositoryNotFoundException", "ImageNotFoundException"):
        return ContainerError(4, f"{what}: {code}")
    if name in ("EndpointConnectionError", "ConnectTimeoutError", "ReadTimeoutError", "SSLError"):
        return ContainerError(7, f"{what}: cannot reach the AWS endpoint ({name})")
    return ContainerError(5, f"{what}: {code}")


def credential_source(session, prefix: str = DEFAULT_PREFIX) -> str:
    """``machine-role`` or ``caller`` for the session's credentials; ContainerError(3) without any."""
    try:
        credentials = session.get_credentials()
    except Exception as exc:  # botocore errors are only importable when boto3 is installed
        raise _aws_error(exc, "reading your AWS credentials", prefix=prefix) from None
    if credentials is None:
        raise ContainerError(3, "no AWS credentials found",
                             hint="Sign in to AWS (for example `aws sso login`). " + MACHINE_ROLE_HINT)
    return "machine-role" if getattr(credentials, "method", "") in MACHINE_ROLE_METHODS else "caller"


@dataclass(frozen=True)
class EcrAuth:
    """An ECR sign-in. The password and the token are never printed (``repr`` hides them)."""

    host: str
    user: str
    password: str = field(repr=False)
    token: str = field(repr=False)  # base64 of user:password, the auth file's format
    expires_at: Any = None


def ecr_authorization(ecr, source: str | None = None, prefix: str = DEFAULT_PREFIX) -> EcrAuth:
    """GetAuthorizationToken for this account's registry. Both secrets are registered for redaction."""
    from pai.edh.credentials import register_secret

    try:
        data = ecr.get_authorization_token()["authorizationData"][0]
    except ContainerError:
        raise
    except Exception as exc:  # botocore errors are only importable when boto3 is installed
        raise _aws_error(exc, "ECR sign-in", source, prefix) from None
    token = str(data.get("authorizationToken") or "")
    try:
        user, _, password = base64.b64decode(token, validate=True).decode("utf-8").partition(":")
    except (ValueError, UnicodeDecodeError):
        raise ContainerError(5, "ECR sign-in returned an unreadable authorization token") from None
    register_secret(token)
    register_secret(password)
    host = urlsplit(str(data.get("proxyEndpoint") or "")).hostname or ""
    if not ECR_HOST_RE.match(host) or not user or not password:
        raise ContainerError(5, "ECR sign-in returned an unexpected answer")
    return EcrAuth(host=host, user=user, password=password, token=token, expires_at=data.get("expiresAt"))


def resolve_digest(ecr, ref: ImageRef, source: str | None = None, prefix: str = DEFAULT_PREFIX) -> str:
    """The digest that the tag (or the given digest) names in ECR now."""
    image_id = {"imageDigest": ref.digest} if ref.digest else {"imageTag": ref.tag}
    try:
        resp = ecr.batch_get_image(repositoryName=ref.repository, imageIds=[image_id], acceptedMediaTypes=MEDIA_TYPES)
    except Exception as exc:
        raise _aws_error(exc, f"looking up {ref.repository}", source, prefix) from None
    images = resp.get("images") or []
    if images:
        digest = (images[0].get("imageId") or {}).get("imageDigest") or ""
        if DIGEST_RE.match(digest) and (not ref.digest or digest == ref.digest):
            return digest
    failure = (resp.get("failures") or [{}])[0]
    raise ContainerError(4, f"{ref.repository}:{ref.tag or ref.digest} is not in ECR "
                            f"({failure.get('failureCode') or 'not found'})",
                         hint="List the tags with: aws ecr list-images --repository-name " + ref.repository)


def _private_runtime_dir(environ: Mapping) -> str | None:
    """$XDG_RUNTIME_DIR when it is this user's own memory-backed directory, else None (the system temp dir)."""
    folder = environ.get("XDG_RUNTIME_DIR")
    if not folder:
        return None
    try:
        info = os.lstat(folder)
    except OSError:
        return None
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        return None
    return str(folder)


@contextlib.contextmanager
def registry_auth_file(auth: EcrAuth, environ: Mapping) -> Iterator[Path]:
    """An owner-only ``config.json`` with the ECR sign-in, in a new 0700 folder; both are removed afterwards.

    Podman reads it with ``--authfile``, Docker with ``--config <folder>``. The file never outlives the pull.
    """
    folder = Path(tempfile.mkdtemp(prefix="pai-ecr-", dir=_private_runtime_dir(environ)))
    try:
        path = folder / "config.json"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"auths": {auth.host: {"auth": auth.token}}}, handle)
        yield path
    finally:
        shutil.rmtree(folder, ignore_errors=True)


# ----------------------------------------------------------------------------------------------- local images

@dataclass
class LocalImage:
    """One PAI repository of one local image."""

    image_id: str
    registry: str
    repository: str
    tags: list = field(default_factory=list)
    digests: list = field(default_factory=list)
    size_bytes: int | None = None
    size: str | None = None
    created_at: str | None = None

    def pinned(self, digest: str | None = None) -> str:
        """The digest reference to run (the requested digest, else the image's own), else the image id."""
        chosen = digest if digest in self.digests else (sorted(self.digests)[0] if self.digests else None)
        return f"{self.registry}/{self.repository}@{chosen}" if chosen else self.image_id

    def row(self, prefix: str) -> dict:
        name = self.repository[len(prefix) + 1:] if self.repository.startswith(prefix + "/") else self.repository
        return {"name": name, "repository": self.repository, "registry": self.registry, "tags": sorted(self.tags),
                "digests": sorted(self.digests), "image_id": self.image_id, "size": self.size,
                "size_bytes": self.size_bytes, "created_at": self.created_at, "reference": self.pinned()}


def human_size(value: Any) -> str | None:
    try:
        size = float(value)
    except (TypeError, ValueError):
        return None
    for unit in ("B", "kB", "MB", "GB", "TB"):
        if size < 1000 or unit == "TB":
            return f"{int(size)} B" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1000
    return None


def _created(value: Any) -> str | None:
    if isinstance(value, (int, float)) and value > 0:
        return datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(value) if value else None


def _is_pai(host: str, path: str, prefix: str) -> bool:
    return bool(ECR_HOST_RE.match(host or "")) and path.startswith(prefix + "/")


def parse_podman_images(text: str, prefix: str = DEFAULT_PREFIX) -> list:
    """``podman images --format json`` (a JSON array) as LocalImage rows of the PAI repositories."""
    try:
        data = json.loads(text or "[]")
    except ValueError:
        raise ContainerError(5, "podman images printed something that is not JSON") from None
    rows = []
    for item in data if isinstance(data, list) else []:
        if not isinstance(item, dict):
            continue
        repos: dict = {}
        for name in list(item.get("RepoTags") or []) + list(item.get("Names") or []):
            parts = _split_reference(name)
            if parts and parts[2] and _is_pai(parts[0], parts[1], prefix):
                entry = repos.setdefault((parts[0], parts[1]), (set(), set()))
                entry[0].add(parts[2])
        for name in item.get("RepoDigests") or []:
            parts = _split_reference(name)
            if parts and parts[3] and DIGEST_RE.match(parts[3]) and _is_pai(parts[0], parts[1], prefix):
                entry = repos.setdefault((parts[0], parts[1]), (set(), set()))
                entry[1].add(parts[3])
        for (host, path), (tags, digests) in sorted(repos.items()):
            rows.append(LocalImage(image_id=str(item.get("Id") or item.get("ID") or ""), registry=host,
                                   repository=path, tags=sorted(tags), digests=sorted(digests),
                                   size_bytes=item.get("Size") if isinstance(item.get("Size"), int) else None,
                                   size=human_size(item.get("Size")),
                                   created_at=_created(item.get("Created") or item.get("CreatedAt"))))
    return rows


def parse_docker_images(text: str, prefix: str = DEFAULT_PREFIX) -> list:
    """``docker images --digests --no-trunc --format '{{json .}}'`` (one JSON object per line) as LocalImage rows."""
    grouped: dict = {}
    for line in (text or "").splitlines():
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except ValueError:
            raise ContainerError(5, "docker images printed something that is not JSON") from None
        host, _, path = str(item.get("Repository") or "").partition("/")
        if not path or not _is_pai(host, path, prefix):
            continue
        key = (str(item.get("ID") or ""), host, path)
        image = grouped.setdefault(key, LocalImage(image_id=key[0], registry=host, repository=path,
                                                   size=str(item.get("Size") or "") or None,
                                                   created_at=str(item.get("CreatedAt") or "") or None))
        tag, digest = str(item.get("Tag") or ""), str(item.get("Digest") or "")
        if TAG_RE.match(tag) and tag not in image.tags:
            image.tags.append(tag)
        if DIGEST_RE.match(digest) and digest not in image.digests:
            image.digests.append(digest)
    return [grouped[k] for k in sorted(grouped, key=lambda k: (k[1], k[2], k[0]))]


def list_local_images(runtime: Runtime, environ: Mapping, runner=subprocess.run,
                      prefix: str = DEFAULT_PREFIX) -> list:
    if runtime.name == "podman":
        argv = [runtime.path, "images", "--format", "json"]
    else:
        argv = [runtime.path, "images", "--digests", "--no-trunc", "--format", "{{json .}}"]
    try:
        out = runner(argv, capture_output=True, text=True, env=runtime_env(environ), timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ContainerError(5, f"cannot list the images of {runtime.name}: {exc}") from None
    if out.returncode != 0:
        tail = _tail(out.stderr)
        raise ContainerError(5, f"{runtime.name} images failed with exit code {out.returncode}"
                                + (f": {tail}" if tail else ""))
    parse = parse_podman_images if runtime.name == "podman" else parse_docker_images
    return parse(out.stdout, prefix)


def find_local_image(ref: ImageRef, images: Sequence) -> LocalImage | None:
    """The local image of ``ref`` (by tag or by digest); refuses a name that several registries hold."""
    candidates = [img for img in images if img.repository == ref.repository
                  and (ref.registry is None or img.registry == ref.registry)
                  and (ref.digest in img.digests if ref.digest else ref.tag in img.tags)]
    registries = sorted({img.registry for img in candidates})
    if len(registries) > 1:
        raise _usage(f"{ref.label} is in the local store from {len(registries)} registries",
                     hint="Pass the full reference: " + ", ".join(f"{r}/{ref.repository}" for r in registries))
    return candidates[0] if candidates else None


def image_present(runtime: Runtime, reference: str, environ: Mapping, runner=subprocess.run) -> bool:
    try:
        out = runner([runtime.path, "image", "inspect", reference], capture_output=True, text=True,
                     env=runtime_env(environ), timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return out.returncode == 0


# ----------------------------------------------------------------------------------------------- login and pull

def runtime_login(runtime: Runtime, auth: EcrAuth, environ: Mapping, runner=subprocess.run) -> None:
    """``<runtime> login --password-stdin``: the password goes on stdin, never into argv."""
    argv = [runtime.path, "login", "--username", auth.user, "--password-stdin", auth.host]
    try:
        out = runner(argv, input=auth.password + "\n", capture_output=True, text=True, env=runtime_env(environ),
                     timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ContainerError(5, f"cannot run {runtime.name} login: {exc}") from None
    if out.returncode != 0:
        tail = _tail(out.stderr or out.stdout)
        raise ContainerError(5, f"{runtime.name} login failed with exit code {out.returncode}"
                                + (f": {tail}" if tail else ""))


def auth_location(runtime: Runtime, environ: Mapping) -> str:
    if runtime.name == "podman":
        if environ.get("REGISTRY_AUTH_FILE"):
            return str(environ["REGISTRY_AUTH_FILE"])
        runtime_dir = environ.get("XDG_RUNTIME_DIR")
        return f"{runtime_dir}/containers/auth.json" if runtime_dir else "podman's default auth file"
    config = environ.get("DOCKER_CONFIG") or os.path.join(str(environ.get("HOME") or "~"), ".docker")
    return os.path.join(config, "config.json")


def _pull_hint(text: str) -> str:
    low = (text or "").lower()
    if "not supported over" in low or "nfs" in low:
        return ("The container storage is on a network file system: rootless storage must be on local disk "
                f"(rootless_storage_path in /etc/containers/storage.conf; `pai edh container check`, {README}).")
    if "insufficient uid" in low or "newuidmap" in low or "subuid" in low:
        return ("Rootless Podman has no subordinate UID range for you: the desktop needs /etc/subuid and "
                f"/etc/subgid ranges, or ignore_chown_errors in /etc/containers/storage.conf ({README}).")
    if "denied" in low or "unauthorized" in low or "403" in low:
        return "The registry refused the pull: check the ECR permissions (`pai edh container policy`)."
    return "See the runtime's message above; `pai edh container check` reviews the desktop's container setup."


def _progress_stream() -> Any:
    """Where a pull's own stdout goes in text mode: this process's stderr, so that stdout keeps only the result
    (Docker prints its progress on stdout). Click's test runner has no file descriptor: then it is discarded."""
    try:
        return sys.stderr.fileno()
    except (AttributeError, OSError, ValueError):  # io.UnsupportedOperation is an OSError and a ValueError
        return subprocess.DEVNULL


def pull_image(ref: ImageRef, *, runtime: Runtime, ecr, environ: Mapping, runner=subprocess.run,
               quiet: bool = False, source: str | None = None, prefix: str = DEFAULT_PREFIX) -> dict:
    """Pull ``ref`` by its digest in ECR and tag it locally (see the module documentation)."""
    auth = ecr_authorization(ecr, source, prefix)
    if ref.registry and ref.registry != auth.host:
        raise _usage(f"{ref.registry} is not this account's registry in this Region ({auth.host})",
                     hint="PAI images come from the ECR registry of the account and Region that EDH runs in.")
    digest = resolve_digest(ecr, ref, source, prefix)
    pinned = f"{auth.host}/{ref.repository}@{digest}"
    status = "present"
    if not image_present(runtime, pinned, environ, runner):
        if not quiet:
            click.echo(f"[pai] pulling {ref.label} ({digest[:19]}) with {runtime.name}", err=True)
        kwargs = {"capture_output": True, "text": True} if quiet else {"stdout": _progress_stream()}
        with registry_auth_file(auth, environ) as authfile:
            if runtime.name == "podman":
                argv = [runtime.path, "pull", "--authfile", str(authfile), pinned]
            else:
                argv = [runtime.path, "--config", str(authfile.parent), "pull", pinned]
            try:
                out = runner(argv, env=runtime_env(environ), **kwargs)
            except OSError as exc:
                raise ContainerError(2, f"cannot run {runtime.path}: {exc.strerror or exc}") from None
        if out.returncode != 0:
            text = getattr(out, "stderr", None) if quiet else None
            tail = _tail(text) if isinstance(text, str) else ""
            raise ContainerError(5, f"{runtime.name} pull failed with exit code {out.returncode}"
                                    + (f": {tail}" if tail else ""), hint=_pull_hint(text or ""))
        status = "pulled"
    tagged = None
    if ref.tag:
        tagged = f"{auth.host}/{ref.repository}:{ref.tag}"
        out = runner([runtime.path, "tag", pinned, tagged], capture_output=True, text=True, env=runtime_env(environ),
                     timeout=60)
        if out.returncode != 0:
            raise ContainerError(5, f"{runtime.name} tag failed with exit code {out.returncode}: {_tail(out.stderr)}")
    return {"image": ref.label, "repository": ref.repository, "registry": auth.host, "digest": digest,
            "reference": pinned, "tag_reference": tagged, "runtime": runtime.name, "status": status,
            "credentials": source}


# ----------------------------------------------------------------------------------------------- run

def _entropy(text: str) -> float:
    counts = Counter(text)
    return -sum(n / len(text) * math.log2(n / len(text)) for n in counts.values())


def looks_secret(value: str) -> bool:
    """True for values that look like credentials: known token formats, keys, or long random-looking strings."""
    value = str(value or "")
    if SECRET_VALUE_RE.search(value):
        return True
    text = value.strip()
    return (len(text) >= 30 and not text.startswith(("/", ".", "~")) and bool(TOKEN_CHARS_RE.match(text))
            and bool(re.search(r"[A-Z]", text)) and bool(re.search(r"[a-z]", text))
            and bool(re.search(r"\d", text)) and _entropy(text) >= 4.3)


def parse_env(items: Sequence, environ: Mapping) -> tuple:
    """(``--env`` items for the runtime, names passed by name). ``NAME`` copies the caller's value without putting it
    on any command line; ``NAME=VALUE`` is refused when the name or the value looks like a secret."""
    argv_items, by_name = [], []
    for item in items:
        name, sep, value = str(item).partition("=")
        if not ENV_NAME_RE.match(name):
            raise _usage(f"invalid --env name {name!r}")
        if name in NEVER_PASSED:
            raise _usage(f"{name} is never passed into a container")
        if sep:
            if SECRET_NAME_RE.search(name) or looks_secret(value):
                raise _usage(f"--env {name}=... would put a secret on the command line",
                             hint=f"Export it in your shell and pass only its name: --env {name}")
            if "\n" in value or "\0" in value:
                raise _usage(f"--env {name}: the value must be a single line")
            argv_items.append(f"{name}={value}")
        else:
            if name not in environ:
                raise _usage(f"--env {name}: {name} is not set in your environment")
            argv_items.append(name)
            by_name.append(name)
    return argv_items, by_name


# Host folders that a container never gets: the host system, and the folders of the container runtimes' sockets,
# storage and logins (``/run`` holds docker.sock, podman/podman.sock, containerd/containerd.sock and the users'
# runtime folders with Podman's registry login). A folder that is one of them, lies inside one of them or contains
# one of them (such as ``/var``) is refused.
PROTECTED_HOST_DIRS = ("/proc", "/sys", "/dev", "/boot", "/etc", "/run", "/var/run", "/var/lib/docker",
                       "/var/lib/containers")
RUNTIME_SOCKET_NAMES = ("docker.sock", "podman.sock", "containerd.sock")
RUNTIME_SOCKET_PATHS = ("docker.sock", "docker/docker.sock", "podman.sock", "podman/podman.sock",
                        "containerd.sock", "containerd/containerd.sock")


def _protected_dirs(environ: Mapping | None = None) -> set:
    environ = os.environ if environ is None else environ
    dirs = set(PROTECTED_HOST_DIRS)
    runtime_dir = environ.get("XDG_RUNTIME_DIR")
    if runtime_dir and os.path.isabs(runtime_dir):
        dirs.add(runtime_dir)  # the user's runtime folder: the rootless Podman socket and its registry login
    return {os.path.normpath(d) for d in dirs} | {os.path.realpath(d) for d in dirs}


def host_mount_problem(real: str, environ: Mapping | None = None) -> bool:
    """True when mounting ``real`` (a resolved path) would give a container the host system or a runtime socket."""
    if real == "/" or os.path.basename(real) in RUNTIME_SOCKET_NAMES:
        return True
    for protected in _protected_dirs(environ):
        if real == protected or real.startswith(protected + "/") or protected.startswith(real.rstrip("/") + "/"):
            return True
    return os.path.isdir(real) and any(os.path.exists(os.path.join(real, s)) for s in RUNTIME_SOCKET_PATHS)


def parse_volume(spec: str) -> str:
    """``SRC[:DST[:ro|rw]]`` with an existing absolute SRC and an absolute DST; never the host's system paths or a
    folder with a container runtime's socket (``host_mount_problem``)."""
    if "," in spec:
        raise _usage(f"invalid --volume {spec!r}: one mount per --volume, without ','")
    parts = spec.split(":")
    if len(parts) > 3 or not parts[0]:
        raise _usage(f"invalid --volume {spec!r}: use SRC[:DST[:ro|rw]]")
    src = os.path.expanduser(parts[0])
    if not os.path.isabs(src) or not os.path.exists(src):
        raise _usage(f"--volume source {parts[0]!r} must be an existing absolute path")
    real = os.path.realpath(src)
    if host_mount_problem(real):
        raise _usage(f"--volume {parts[0]!r} would give the container the host system or the container runtime",
                     hint="Mount only your own data and code folders (not /etc, /run, /var or a folder that holds "
                          "a runtime socket).")
    dst = parts[1] if len(parts) >= 2 and parts[1] else src
    if not dst.startswith("/"):
        raise _usage(f"--volume destination {dst!r} must be an absolute path")
    if len(parts) == 3 and parts[2] not in ("ro", "rw"):
        raise _usage(f"--volume option {parts[2]!r} must be ro or rw")
    return ":".join([src, dst] + ([parts[2]] if len(parts) == 3 else []))


def run_argv(runtime: Runtime, image: str, command: Sequence, *, gpu: bool, tty: bool = False,
             interactive: bool = False, env_items: Sequence = (), volumes: Sequence = (), workdir: str | None = None,
             network: str | None = None, ipc: str | None = None, shm_size: str | None = None,
             name: str | None = None, user: str | None = None, userns: str | None = None,
             entrypoint: str | None = None) -> list:
    """The runtime's argv. Never ``--privileged``; values passed by name stay out of it."""
    argv = [runtime.path, "run", "--rm"]
    if tty:
        argv.append("-it")
    elif interactive:
        argv.append("-i")
    if gpu:
        argv += ["--device", CDI_GPU_ALL]
    for item in env_items:
        argv += ["--env", item]
    for volume in volumes:
        argv += ["--volume", volume]
    for flag, value in (("--workdir", workdir), ("--network", network), ("--ipc", ipc), ("--shm-size", shm_size),
                        ("--name", name), ("--user", user), ("--userns", userns)):
        if value:
            argv += [flag, value]
    if entrypoint is not None:
        argv += ["--entrypoint", entrypoint]
    return argv + [image] + list(command)


def _execve(argv: Sequence, env: Mapping) -> int:
    """Replace this process with the runtime, so the container's exit code and signals are the runtime's own."""
    sys.stdout.flush()
    sys.stderr.flush()
    os.execve(argv[0], list(argv), dict(env))
    return 127  # pragma: no cover - execve does not return


# ----------------------------------------------------------------------------------------------- policy

def partition_of(region: str) -> str:
    return "aws-cn" if region.startswith("cn-") else ("aws-us-gov" if region.startswith("us-gov-") else "aws")


def render_policy(template: Mapping | str | None = None, *, account: str, region: str, prefix: str) -> dict:
    """The read-only ECR policy (``POLICY_TEMPLATE`` unless ``template`` is given) for one account and Region."""
    if not ACCOUNT_RE.match(account or ""):
        raise _usage(f"invalid AWS account id {account!r} (12 digits)")
    if not REGION_RE.match(region or ""):
        raise _usage(f"invalid AWS Region {region!r}")
    if not PREFIX_RE.match(prefix or ""):
        raise _usage(f"invalid repository prefix {prefix!r}")
    if template is None:
        template = POLICY_TEMPLATE
    text = template if isinstance(template, str) else json.dumps(template)
    text = (text.replace("<partition>", partition_of(region)).replace("<region>", region)
            .replace("<account-id>", account).replace("<repository-prefix>", prefix))
    doc = json.loads(text)
    if "<" in json.dumps(doc):
        raise ContainerError(5, "the policy template has an unknown placeholder")
    return doc


# ----------------------------------------------------------------------------------------------- CLI glue

class _Env:
    """What a command needs from its surroundings; tests inject these through ctx.obj."""

    def __init__(self, ctx):
        self.obj = ctx.obj if isinstance(ctx.obj, dict) else {}
        self.environ = self.obj.get("environ") if self.obj.get("environ") is not None else os.environ
        self.which = self.obj.get("which") or shutil.which
        self.runner = self.obj.get("runner") or subprocess.run
        self.execve = self.obj.get("execve") or _execve
        self.cdi_dirs = self.obj.get("cdi_dirs") or CDI_SPEC_DIRS
        self.mounts_file = self.obj.get("mounts_file") or MOUNTS_FILE
        self.x11_dir = self.obj.get("x11_dir") or X11_SOCKET_DIR
        self.uid = self.obj.get("uid") if self.obj.get("uid") is not None else os.getuid()

    def tty(self) -> bool:
        if "tty" in self.obj:
            return bool(self.obj["tty"])
        return sys.stdin.isatty() and sys.stdout.isatty()

    def runtime(self, choice: str | None) -> Runtime:
        return find_runtime(choice, self.environ, self.which)

    def settings(self):
        if "settings" in self.obj:
            return self.obj["settings"]
        try:
            from pai.edh.config import load_settings

            return load_settings(cluster_id=self.obj.get("cluster_id"))
        except (ValueError, OSError):
            return None  # container commands do not need EDH settings

    def region(self, explicit: str | None, ref: ImageRef | None = None) -> str:
        """The Region of the PAI registry: --region, the full reference's own Region, edh.region (EDH's Region,
        which PAI shares), AWS_REGION, AWS_DEFAULT_REGION, this EC2 instance's Region, PAI's aws.region, the AWS
        profile's Region. Never a built-in one: without any of them the command stops with a hint."""
        in_ref = ECR_HOST_RE.match(ref.registry).group("region") if ref is not None and ref.registry else None
        if explicit and in_ref and explicit != in_ref:
            raise _usage(f"{ref.registry} is in {in_ref}, not in {explicit}")
        found = explicit or in_ref or self._configured_region()
        if found and not REGION_RE.match(str(found)):
            raise _usage(f"invalid AWS Region {found!r}")
        if found:
            return str(found)
        raise _usage("cannot tell the AWS Region of the PAI registry",
                     hint="Pass --region <region>, set edh.region (`pai edh init`) or set AWS_REGION.")

    def _edh_region(self) -> str | None:
        """edh.region of config.json; tests inject it as ``edh_region``."""
        if "edh_region" in self.obj:
            return self.obj["edh_region"] or None
        try:
            from pai import config as pai_config  # raises FileNotFoundError outside a repository checkout

            configured = pai_config.get("edh.region")
        except (FileNotFoundError, ValueError):
            return None
        if not isinstance(configured, str):
            return None
        return configured.strip() or None

    def _configured_region(self) -> str | None:
        configured = self._edh_region()
        if configured:
            return configured
        for key in ("AWS_REGION", "AWS_DEFAULT_REGION"):
            if str(self.environ.get(key) or "").strip():
                return str(self.environ[key]).strip()
        found = self.obj["imds_region"] if "imds_region" in self.obj else imds_region()
        if found:
            return found
        settings = self.settings()  # adds PAI's own aws.region
        if settings is not None and getattr(settings, "region", None):
            return settings.region
        try:
            return self.session(None).region_name or None
        except ContainerError:
            return None
        except Exception:  # noqa: BLE001 - an unusable AWS profile only means no Region from it
            return None

    def session(self, region: str | None):
        if self.obj.get("aws_session") is not None:
            return self.obj["aws_session"]
        try:
            import boto3  # lazy: keeps `pai --help` fast
        except ImportError:
            raise ContainerError(2, "the AWS SDK for Python (boto3) is not installed") from None
        settings = self.settings()
        profile = getattr(settings, "aws_profile", None) if settings is not None else None
        try:
            return boto3.session.Session(profile_name=profile or None, region_name=region)
        except Exception as exc:  # botocore's ProfileNotFound
            raise _aws_error(exc, "opening the AWS session") from None


def _json_mode(ctx, as_json: bool) -> bool:
    from pai.edh.output import resolve_format

    obj = ctx.obj if isinstance(ctx.obj, dict) else {}
    return resolve_format(bool(as_json or obj.get("json"))) == "json"


def _fail(ctx, command: str, json_mode: bool, err: ContainerError, warnings: Sequence[str] = ()) -> None:
    from pai.edh.credentials import redact
    from pai.edh.output import EXIT_NAMES, emit

    if json_mode:
        error = {"code": EXIT_NAMES.get(err.code, "edh-error"), "exit": err.code, "message": err.message}
        if err.hint:
            error["hint"] = err.hint
        emit(None, "json", command=command, error=error, ok=False, warnings=list(warnings))
    else:
        for warning in warnings:
            click.secho(f"warning: {redact(warning)}", fg="yellow", err=True)
        click.secho(f"error: {redact(err.message)}", fg="red", err=True)
        if err.hint:
            click.echo(redact(err.hint), err=True)
    ctx.exit(err.code)


def _ok(command: str, json_mode: bool, data: Any, lines: Sequence[str], warnings: Sequence[str] = ()) -> None:
    from pai.edh.credentials import redact
    from pai.edh.output import emit

    if json_mode:
        emit(data, "json", command=command, warnings=list(warnings))
        return
    for line in lines:
        click.echo(redact(line))
    for warning in warnings:
        click.secho(f"warning: {redact(warning)}", fg="yellow", err=True)


def _iso(value: Any) -> str | None:
    if isinstance(value, datetime):
        moment = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(value) if value else None


_runtime_option = click.option("--runtime", "runtime_choice", type=click.Choice(("auto",) + RUNTIMES), default=None,
                               help=f"Container runtime (default: ${ENV_RUNTIME}, else podman, else docker).")
_region_option = click.option("--region", default=None,
                              help="AWS Region of the PAI registry (default: edh.region, AWS_REGION, "
                                   "AWS_DEFAULT_REGION, this desktop's Region; never a built-in one).")
_prefix_option = click.option("--repository-prefix", default=DEFAULT_PREFIX, show_default=True,
                              help="Prefix of the PAI ECR repositories.")
_json_option = click.option("--json", "as_json", is_flag=True, help="Print one JSON document (envelope pai.edh/v1).")


@click.group(name="container")
def container():
    """PAI images from Amazon ECR on EDH desktops: rootless Podman, GPUs through CDI.

    \b
    pai edh container login                              sign Podman in to the PAI registry (12 hours)
    pai edh container pull isaac-lab:latest              pull the digest the tag names now
    pai edh container run isaac-lab -- nvidia-smi -L     the GPUs, inside the container
    pai edh container list                               the PAI images on this desktop
    pai edh container check                              runtime, storage, GPUs, CDI and AWS credentials
    pai edh container policy                             the read-only ECR policy of the one-time setup
    """


@container.command(name="login")
@_runtime_option
@_region_option
@_json_option
@click.pass_context
def login_cmd(ctx, runtime_choice, region, as_json):
    """Sign the container runtime in to this account's ECR registry (valid 12 hours).

    Uses your AWS credentials, or on an EDH desktop the desktop's instance role. The password reaches the runtime
    on stdin only. `pull` and `run --pull` do not need this: they sign in for each pull and keep nothing.
    """
    json_mode = _json_mode(ctx, as_json)
    env = _Env(ctx)
    warnings = []
    try:
        runtime = env.runtime(runtime_choice)
        session = env.session(env.region(region))
        source = credential_source(session)
        auth = ecr_authorization(session.client("ecr"), source)
        runtime_login(runtime, auth, env.environ, env.runner)
    except ContainerError as err:
        _fail(ctx, "container.login", json_mode, err)
        return
    stored = auth_location(runtime, env.environ)
    if runtime.name == "docker":
        warnings.append(f"Docker keeps this login in {stored} until `docker logout {auth.host}` (it expires after "
                        "12 hours), unless a credential helper is configured")
    data = {"registry": auth.host, "runtime": runtime.name, "expires_at": _iso(auth.expires_at),
            "credentials": source, "stored_in": stored}
    lines = [f"Logged in to {auth.host} with {runtime.name}"
             + (f" until {data['expires_at']}" if data["expires_at"] else "")
             + f" ({CREDENTIAL_LABELS[source]}).",
             f"The login is kept in {stored}."]
    _ok("container.login", json_mode, data, lines, warnings)


@container.command(name="pull")
@click.argument("image")
@_runtime_option
@_region_option
@_prefix_option
@_json_option
@click.pass_context
def pull_cmd(ctx, image, runtime_choice, region, repository_prefix, as_json):
    """Pull a PAI image from ECR by the digest its tag names now, and tag it locally.

    IMAGE is NAME[:TAG] or NAME@sha256:<digest> of a PAI repository, or its full ECR reference.
    """
    json_mode = _json_mode(ctx, as_json)
    env = _Env(ctx)
    try:
        ref = parse_image_ref(image, repository_prefix)
        runtime = env.runtime(runtime_choice)
        session = env.session(env.region(region, ref))
        source = credential_source(session, repository_prefix)
        result = pull_image(ref, runtime=runtime, ecr=session.client("ecr"), environ=env.environ, runner=env.runner,
                            quiet=json_mode, source=source, prefix=repository_prefix)
    except ContainerError as err:
        _fail(ctx, "container.pull", json_mode, err)
        return
    lines = [f"{result['status']}: {result['image']} ({runtime.name}, {CREDENTIAL_LABELS[source]})",
             f"digest: {result['digest']}", f"image:  {result['reference']}"]
    if result["tag_reference"]:
        lines.append(f"tag:    {result['tag_reference']}")
    _ok("container.pull", json_mode, result, lines)


@container.command(name="run")
@click.argument("image")
@click.argument("command", nargs=-1, type=click.UNPROCESSED)
@click.option("--gpu", type=click.Choice(["auto", "on", "off"]), default="auto", show_default=True,
              help=f"Pass the NVIDIA GPUs ({CDI_GPU_ALL}): when present, always (fail without them), or never.")
@click.option("--env", "-e", "envs", multiple=True, metavar="NAME[=VALUE]",
              help="Set a variable in the container; NAME alone passes your own value by name (use it for secrets).")
@click.option("--volume", "-v", "volumes", multiple=True, metavar="SRC[:DST[:ro|rw]]",
              help="Mount a host folder or file (repeatable); host system folders and runtime sockets are refused.")
@click.option("--workdir", "-w", default=None, help="Working directory inside the container.")
@click.option("--interactive", "-i", is_flag=True, help="Keep stdin attached (for pipes; a terminal gets -it).")
@click.option("--gui", is_flag=True,
              help="Show windows on this desktop's display (only your own user may connect: xhost +SI:localuser).")
@click.option("--network", type=click.Choice(["host", "none"]), default=None,
              help="Use the host's network, or none (default: the runtime's own private network, no port "
                   "published). With host, servers in the container listen on this desktop's network "
                   "interfaces, reachable by whatever the desktop's security group lets in.")
@click.option("--ipc", type=click.Choice(["host"]), default=None, help="Share the host's IPC namespace.")
@click.option("--shm-size", default=None, help="Size of /dev/shm, for example 8g.")
@click.option("--name", default=None, help="Container name.")
@click.option("--user", "-u", default=None, metavar="USER[:GROUP]", help="User inside the container.")
@click.option("--userns", default=None, metavar="keep-id[:uid=N,gid=N]",
              help="Podman user namespace mode, for images that run as a fixed non-root user.")
@click.option("--entrypoint", default=None, help="Replace the image's entrypoint ('' removes it).")
@click.option("--pull", "pull_missing", is_flag=True, help="Pull the image first when it is not on this desktop.")
@_runtime_option
@_region_option
@_prefix_option
@click.option("--dry-run", is_flag=True, help="Print the runtime command instead of running it.")
@click.option("--json", "as_json", is_flag=True, help="With --dry-run: print the plan as one JSON document.")
@click.pass_context
def run_cmd(ctx, image, command, gpu, envs, volumes, workdir, interactive, gui, network, ipc, shm_size, name, user,
            userns, entrypoint, pull_missing, runtime_choice, region, repository_prefix, dry_run, as_json):
    """Run a command in a pulled PAI image and exit with the container's exit code.

    IMAGE is NAME[:TAG] or NAME@sha256:<digest> of a PAI repository, or its full ECR reference. The container
    runs the local digest of the image. Put the command after `--`, so that its own options are not read as
    options of `run`:

    \b
        pai edh container run isaac-lab -- nvidia-smi -L
        pai edh container run isaac-lab -v ~/work:/workspace/work -e HF_TOKEN -- python train.py

    The container's output is its own; with --json (or PAI_EDH_OUTPUT=json) only --dry-run plans and errors
    are JSON documents.
    """
    json_mode = _json_mode(ctx, as_json)
    env = _Env(ctx)
    warnings = []
    try:
        if as_json and not dry_run:
            raise _usage("--json needs --dry-run: a running container writes its own output")
        ref = parse_image_ref(image, repository_prefix)
        runtime = env.runtime(runtime_choice)
        env_items, by_name = parse_env(envs, env.environ)
        mounts = [parse_volume(v) for v in volumes]
        if workdir and not workdir.startswith("/"):
            raise _usage(f"--workdir {workdir!r} must be an absolute path inside the container")
        if name and not CONTAINER_NAME_RE.match(name):
            raise _usage(f"invalid container name {name!r}")
        if user and not USER_SPEC_RE.match(user):
            raise _usage(f"invalid --user {user!r} (USER[:GROUP], names or numbers)")
        if userns and (runtime.name != "podman" or not USERNS_RE.match(userns)):
            raise _usage(f"--userns {userns!r} needs podman and the form keep-id[:uid=N,gid=N]")
        if shm_size and not SHM_RE.match(shm_size.lower()):
            raise _usage(f"invalid --shm-size {shm_size!r} (for example 8g)")
        if entrypoint is not None and (re.search(r"\s", entrypoint) or looks_secret(entrypoint)):
            raise _usage("--entrypoint takes one executable (put its arguments after `--`)")
        xhost_arg = None
        if gui:
            if not env.environ.get("DISPLAY"):
                raise _usage("--gui needs a graphical session: DISPLAY is not set")
            if not os.path.isdir(env.x11_dir):
                raise _usage(f"--gui needs the X11 sockets in {env.x11_dir}")
            if "DISPLAY" not in env_items:
                env_items.append("DISPLAY")
                by_name.append("DISPLAY")
            mounts.append(f"{env.x11_dir}:{X11_SOCKET_DIR}:ro")
            account = str(env.environ.get("USER") or "")
            if re.match(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,31}$", account):
                xhost_arg = f"+SI:localuser:{account}"
        local = find_local_image(ref, list_local_images(runtime, env.environ, env.runner, repository_prefix))
        pulled = None
        reference = local.pinned(ref.digest) if local is not None else None
        if local is None and pull_missing:
            session = env.session(env.region(region, ref))
            source = credential_source(session, repository_prefix)
            ecr = session.client("ecr")
            if dry_run:  # read-only: what would be pulled, nothing is downloaded
                auth = ecr_authorization(ecr, source, repository_prefix)
                if ref.registry and ref.registry != auth.host:
                    raise _usage(f"{ref.registry} is not this account's registry in this Region ({auth.host})")
                reference = f"{auth.host}/{ref.repository}@{resolve_digest(ecr, ref, source, repository_prefix)}"
                pulled = {"status": "would pull", "reference": reference}
            else:
                pulled = pull_image(ref, runtime=runtime, ecr=ecr, environ=env.environ, runner=env.runner,
                                    quiet=json_mode, source=source, prefix=repository_prefix)
                local = find_local_image(ref, list_local_images(runtime, env.environ, env.runner,
                                                                repository_prefix))
                reference = local.pinned(ref.digest) if local is not None else None
        if reference is None:
            raise ContainerError(4, f"{ref.label} is not on this desktop ({runtime.name})",
                                 hint=f"Pull it first: pai edh container pull {ref.label}  (or add --pull)")
        gpus = gpu_count(env.environ, env.which, env.runner) if gpu != "off" else 0
        devices = cdi_devices(env.environ, env.which, env.runner, env.cdi_dirs) if gpus else set()
        if gpu == "on" and gpus == 0:
            raise _usage("--gpu on, but no NVIDIA GPU is visible on this machine (nvidia-smi -L)")
        if gpu == "on" and CDI_GPU_ALL not in devices:
            raise _usage(f"--gpu on, but no CDI specification provides {CDI_GPU_ALL}", hint=CDI_HINT)
        use_gpu = gpus > 0 and CDI_GPU_ALL in devices
        if gpus and not use_gpu:
            warnings.append(f"the GPUs are not passed: no CDI specification provides {CDI_GPU_ALL} "
                            "(`pai edh container check`; --gpu on makes this an error)")
        argv = run_argv(runtime, reference, command, gpu=use_gpu, tty=env.tty(), interactive=interactive,
                        env_items=env_items, volumes=mounts, workdir=workdir, network=network, ipc=ipc,
                        shm_size=shm_size.lower() if shm_size else None, name=name, user=user, userns=userns,
                        entrypoint=entrypoint)
    except ContainerError as err:
        _fail(ctx, "container.run", json_mode, err, warnings)
        return
    if runtime.name == "docker":
        warnings.append("running with Docker: unless Docker runs rootless, its daemon runs as root")
    if network == "host":
        warnings.append("--network host: servers in the container listen on this desktop's network interfaces, "
                        "reachable by whatever the desktop's security group lets in")
    if dry_run:
        plan = {"runtime": runtime.name, "image": ref.label, "reference": reference, "gpus": gpus if use_gpu else 0,
                "argv": argv, "env_names": sorted(by_name), "xhost": xhost_arg, "pulled": pulled}
        lines = [shlex.join(argv)] + [f"with {n} from your environment" for n in sorted(by_name)]
        if xhost_arg:
            lines.append(f"after: xhost {xhost_arg}")
        _ok("container.run", json_mode, plan, lines, warnings)
        return
    if xhost_arg:
        xhost = env.which("xhost", path=env.environ.get("PATH"))
        result = None
        if xhost:
            try:
                result = env.runner([xhost, xhost_arg], capture_output=True, text=True, env=runtime_env(env.environ),
                                    timeout=30)
            except (OSError, subprocess.TimeoutExpired):
                result = None
        if result is None or result.returncode != 0:
            warnings.append(f"could not run `xhost {xhost_arg}`: windows may not open")
    from pai.edh.credentials import redact

    for warning in warnings:
        click.secho(f"warning: {redact(warning)}", fg="yellow", err=True)
    click.echo(f"[pai] {runtime.name}: {ref.label} ({reference.rsplit('@', 1)[-1][:19]}), "
               f"{gpus if use_gpu else 0} GPU(s)", err=True)
    try:
        code = env.execve(argv, runtime_env(env.environ, keep=by_name))
    except OSError as exc:
        _fail(ctx, "container.run", json_mode, ContainerError(2, f"cannot run {runtime.path}: {exc.strerror or exc}"))
        return
    ctx.exit(int(code))


@container.command(name="list")
@_runtime_option
@_prefix_option
@_json_option
@click.pass_context
def list_cmd(ctx, runtime_choice, repository_prefix, as_json):
    """List the PAI images on this desktop (the runtime's local store)."""
    json_mode = _json_mode(ctx, as_json)
    env = _Env(ctx)
    try:
        runtime = env.runtime(runtime_choice)
        images = list_local_images(runtime, env.environ, env.runner, repository_prefix)
    except ContainerError as err:
        _fail(ctx, "container.list", json_mode, err)
        return
    rows = [img.row(repository_prefix) for img in images]
    if not rows:
        lines = ["No PAI images on this desktop yet. Pull one: pai edh container pull isaac-lab:latest"]
    else:
        lines = [f"{'NAME':<22} {'TAGS':<18} {'DIGEST':<20} {'SIZE':>9}  CREATED"]
        lines += [f"{r['name']:<22} {','.join(r['tags']) or '-':<18} {(r['digests'] or ['-'])[0][:19]:<20} "
                  f"{r['size'] or '?':>9}  {r['created_at'] or '?'}" for r in rows]
    _ok("container.list", json_mode, {"runtime": runtime.name, "images": rows}, lines)


@container.command(name="check")
@_runtime_option
@_json_option
@click.pass_context
def check_cmd(ctx, runtime_choice, as_json):
    """Check this desktop's container setup: runtime, rootless mode, storage, GPUs, CDI and AWS credentials.

    Read-only: nothing is installed or changed. Exits 9 when a check fails.
    """
    json_mode = _json_mode(ctx, as_json)
    env = _Env(ctx)
    checks = []

    def add(check_id, status, message, hint=None):
        checks.append({"id": check_id, "status": status, "message": message, **({"hint": hint} if hint else {})})

    runtime = None
    try:
        runtime = env.runtime(runtime_choice)
    except ContainerError as err:
        add("runtime", "fail", err.message, err.hint)
    if runtime is not None:
        _check_runtime(runtime, env, add)
    gpus = gpu_count(env.environ, env.which, env.runner)
    if gpus == 0:
        add("gpu", "skip", "no NVIDIA GPU is visible on this machine (nvidia-smi -L)")
    else:
        add("gpu", "pass", f"{gpus} NVIDIA GPU(s)")
        devices = cdi_devices(env.environ, env.which, env.runner, env.cdi_dirs)
        if CDI_GPU_ALL in devices:
            add("cdi", "pass", f"the CDI specification provides {CDI_GPU_ALL}")
        else:
            add("cdi", "fail", f"no CDI specification provides {CDI_GPU_ALL}", CDI_HINT)
    try:
        session = env.session(env.region(None))
        source = credential_source(session)
        add("aws", "pass", f"AWS credentials: {CREDENTIAL_LABELS[source]}")
    except ContainerError as err:
        add("aws", "warn", err.message, err.hint)
    failed = [c for c in checks if c["status"] == "fail"]
    data = {"runtime": runtime.name if runtime else None, "checks": checks}
    if json_mode:
        from pai.edh.output import EXIT_CHECKS_FAILED, emit

        error = ({"code": "checks-failed", "exit": EXIT_CHECKS_FAILED, "message": f"{len(failed)} check(s) failed"}
                 if failed else None)
        emit(data, "json", command="container.check", error=error, ok=not failed)
    else:
        lines = [f"{c['status'].upper():<5} {c['id']:<10} {c['message']}"
                 + (f"\n      {c['hint']}" if c.get("hint") else "") for c in checks]
        _ok("container.check", False, data, lines)
    if failed:
        ctx.exit(9)


def _check_runtime(runtime: Runtime, env: _Env, add) -> None:
    argv = ([runtime.path, "info", "--format", "json"] if runtime.name == "podman"
            else [runtime.path, "info", "--format", "{{json .}}"])
    try:
        out = env.runner(argv, capture_output=True, text=True, env=runtime_env(env.environ), timeout=60)
        info = json.loads(out.stdout or "{}") if out.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired, ValueError):
        info = None
    if not isinstance(info, dict):
        add("runtime", "fail", f"{runtime.name} info failed", "Run it yourself to see the runtime's message.")
        return
    if runtime.name == "podman":
        version = ((info.get("version") or {}).get("Version")) or "?"
        rootless = bool(((info.get("host") or {}).get("security") or {}).get("rootless"))
        add("runtime", "pass" if rootless else "warn", f"podman {version}, " + ("rootless" if rootless else "as root"),
            None if rootless else "Run pai edh container as your own user, not as root.")
        store = info.get("store") or {}
        _check_storage(str(store.get("graphRoot") or ""), str(store.get("graphDriverName") or ""), env, add)
        return
    version = info.get("ServerVersion") or "?"
    rootless = any("rootless" in str(o) for o in info.get("SecurityOptions") or [])
    add("runtime", "pass" if rootless else "warn", f"docker {version}, " + ("rootless" if rootless else "rootful"),
        None if rootless else "Docker's daemon runs as root: membership in the docker group is root on this "
                              "machine. Rootless Podman is the default for PAI containers.")
    if "CDISpecDirs" in info:
        if info.get("CDISpecDirs"):
            add("docker-cdi", "pass", "Docker has CDI enabled")
        else:
            add("docker-cdi", "fail", "Docker has CDI disabled",
                'Enable it in /etc/docker/daemon.json ({"features": {"cdi": true}}) or use Podman.')
    else:
        add("docker-cdi", "warn", "cannot tell whether Docker has CDI enabled (Docker Engine 25 or later needed)")


def _check_storage(graph_root: str, driver: str, env: _Env, add) -> None:
    if not graph_root:
        add("storage", "warn", "podman reports no storage location")
        return
    try:
        mounts = Path(env.mounts_file).read_text(encoding="utf-8", errors="replace")
    except OSError:
        mounts = ""
    real = os.path.realpath(graph_root)
    kind = filesystem_type(real, mounts) if mounts else None
    if kind in NETWORK_FILESYSTEMS:
        add("storage", "fail", f"container storage {graph_root} is on {kind}",
            "Rootless storage must be on local disk, not on the shared home: set rootless_storage_path in "
            f"/etc/containers/storage.conf ({README}).")
        return
    try:
        info = os.stat(real)
    except OSError:
        info = None
    if info is not None and (info.st_uid != env.uid or info.st_mode & 0o022):
        add("storage", "fail", f"container storage {graph_root} can be changed by other users",
            "It must belong to you and not be group- or world-writable.")
        return
    unsafe = unsafe_ancestor(real, env.uid)
    if unsafe:
        add("storage", "fail", f"container storage {graph_root} is inside {unsafe}, which another user can change",
            "Every folder above the storage must belong to root or to you; a shared folder such as /var/tmp needs "
            "its sticky bit. Remove a folder that another user created there, or choose another storage path.")
        return
    add("storage", "pass", f"container storage {graph_root} ({driver or '?'}"
        + (f" on {kind}" if kind else "") + ")")


def unsafe_ancestor(path: str, uid: int, lstat=os.lstat) -> str | None:
    """The first folder above ``path`` that another user could rename or replace, else None.

    Safe: owned by root or by ``uid``, and writable by others only with the sticky bit (as /tmp and /var/tmp are).
    A folder that another user pre-created under /var/tmp is unsafe even when the storage inside belongs to you.
    """
    current = os.path.dirname(os.path.normpath(path))
    while True:
        try:
            info = lstat(current)
        except OSError:
            info = None  # not there yet: the runtime creates it with the caller's ownership
        if info is not None:
            if info.st_uid not in (0, uid):
                return current
            if info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX:
                return current
        parent = os.path.dirname(current)
        if parent == current:
            return None
        current = parent


@container.command(name="policy")
@click.option("--account-id", default=None, help="AWS account of the PAI ECR repositories (default: your caller identity).")
@click.option("--region", default=None, help="AWS Region of the repositories.")
@_prefix_option
@_json_option
@click.pass_context
def policy_cmd(ctx, account_id, region, repository_prefix, as_json):
    """Print the read-only ECR policy that lets EDH's desktop role pull the PAI images.

    The policy allows ecr:GetAuthorizationToken (which has no resource-level form) and pulling from the PAI
    repositories only: no push, delete or listing. PAI's Terraform creates it (``enable_desktop_containers`` in
    edh-on-aws/infra, from the same document) and the one-time setup attaches it to EDH's desktop role (bundle
    step OP-I3, detached again in the teardown); PAI's code never attaches anything to EDH's roles. Every desktop of
    the cluster shares that role, so every EDH user's desktop can then pull the PAI images. This command prints
    the document for review.
    """
    json_mode = _json_mode(ctx, as_json)
    env = _Env(ctx)
    try:
        region_name = env.region(region)
        account = account_id
        if not account:
            try:
                account = env.session(region_name).client("sts").get_caller_identity()["Account"]
            except ContainerError:
                raise
            except Exception as exc:
                raise _aws_error(exc, "reading the caller identity") from None
        doc = render_policy(account=str(account), region=region_name, prefix=repository_prefix)
    except ContainerError as err:
        _fail(ctx, "container.policy", json_mode, err)
        return
    settings = env.settings()
    cluster = getattr(settings, "cluster_id", None) if settings is not None else None
    role_parameter = f"/edh/{cluster or '<cluster_id>'}/configuration/VdiNodeIAMRole"
    prefix_var = [] if repository_prefix == DEFAULT_PREFIX else [f"desktop_ecr_repository_prefix = \"{repository_prefix}\""]
    setup = [
        "In edh-on-aws/infra set enable_desktop_containers = true"
        + (f" and {prefix_var[0]}" if prefix_var else "") + ", then terraform apply (PAI creates the policy)",
        "terraform -chdir=edh-on-aws/infra output desktop_ecr_policy   # the PAI policy and EDH's desktop role",
        "The one-time setup attaches it to EDH's desktop role: bundle step OP-I3 (its Terraform root for the EDH "
        "side, or the runbook's command); `pai edh admin bundle verify --aws` checks it, the teardown (OP-T2) "
        "detaches it",
    ]
    if json_mode:
        from pai.edh.output import emit

        emit({"policy": doc, "terraform_variable": "enable_desktop_containers", "terraform_output": "desktop_ecr_policy",
              "bundle_step": "OP-I3", "attach_to_role_parameter": role_parameter, "setup": setup}, "json",
             command="container.policy")
        return
    click.echo(json.dumps(doc, indent=2))
    click.echo(f"\nRendered for account {account} and Region {region_name} (change them with --account-id, --region).\n"
               "One-time setup: PAI's Terraform creates this policy and the setup attaches it to EDH's desktop role "
               f"({role_parameter}, shared by every desktop of the cluster):\n"
               + "\n".join(f"  {line}" for line in setup), err=True)


def register(group: click.Group) -> None:
    """Register `container` on the `pai edh` group."""
    group.add_command(container)
