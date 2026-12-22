"""Amazon EKS through EDH: the calls behind ``pai edh eks`` and the EKS backend of ``pai edh run``.

EDH's "Amazon EKS Containers" feature creates a Kubernetes Job on an EKS cluster that is tagged visible for the EDH
cluster. EDH creates it with its own controller identity and labels it with the signed-in user (``edh_JobOwner``)
and the EDH cluster (``edh_ClusterId``); it lists and deletes only the signed-in user's Jobs. A PAI cluster runs
these Jobs only through the PAI EKS front door (``edh-on-aws/eks``, one per cluster, Kubernetes 1.36 or later): a
namespace (default ``edh-jobs``) that EDH's identity may use, and native Kubernetes admission policies that turn
EDH's GPU request into a runnable job (a ``nvidia.com/gpu`` limit, the EDH node pool, the job service account
``pai-edh-job``, shared memory, a deadline, the outputs) and refuse every Job they did not complete.

Every call here goes to EDH with the engineer's own scoped EDH token; no AWS credentials are needed to submit,
list or cancel:

======  ==================================  ===================================================================
GET     /api/containers/eks/list_clusters   names of the visible clusters (always without query parameters)
GET     /api/containers/eks/jobs            the caller's Jobs in one namespace across every visible cluster;
                                            EDH requires ``cluster`` and does not use it, ``namespace`` is sent
POST    /api/containers/eks/job             submit, form fields (in EDH 26.11.0's code; its published API
                                            description lacks this operation)
DELETE  /api/containers/eks/job             delete one of the caller's Jobs, form fields
GET     /api/containers/ecr/repository      images of the repositories tagged visible (always without query
                                            parameters)
======  ==================================  ===================================================================

``GET /api/containers/eks/job`` is not used: in EDH 26.11.0 it refuses the Jobs that EDH itself creates.

EDH's listing returns each Job as the Kubernetes Python client's ``to_dict()`` (snake_case keys, timestamps as
``2026-12-18 09:12:05+00:00``), keyed by the Job's UID, with ``pod_ips``, ``images`` and ``eks_cluster`` added. When
EDH cannot list a cluster's Jobs or pods it leaves them out and still answers 200, so an empty listing means
"unknown", never "no job" or "gone". One visible cluster that EDH cannot reach fails the whole listing.

What is offered comes from the team's settings, ``edh.eks`` in ``config.json``: ``pai edh init`` writes them from
each front door's metadata (``team_record``), and they never hold a secret::

    "eks": {
      "defaultCluster": "<cluster>",
      "clusters": {
        "<cluster>": {
          "namespace": "edh-jobs", "kubernetesVersion": "1.36", "ready": true,
          "pools": {"gpu": {"instanceTypes": ["g6e.4xlarge"], "gpusPerNode": 1, "maxNodes": 2}},
          "limits": {"maxCpu": 16, "maxMemoryGib": 128, "maxJobSeconds": 86400, "jobTtlSeconds": 86400},
          "quota": {"gpus": 2}, "outputs": {"bucket": "<bucket>", "prefix": "edh-runs/"},
          "logGroup": null, "logStreamPrefix": null,
          "profiles": {"gpu-check": {"image": "<registry>/<repository>@sha256:<64 hex>", "tagUri": "...",
                                     "gpus": 1, "cpu": 4, "memoryGib": 16, "pool": "gpu", "maxRuntimeS": 1800,
                                     "defaultRuntimeS": 900, "allowedEnv": ["TASK"], "allowCommand": false}}
        }
      }
    }

Keys may be camelCase or snake_case. A visible cluster without a record here is not approved for the team: nothing
is submitted to it. The record of a cluster can also be the front door's metadata as it is.

``EKS_INTERFACE`` (see ``pai.edh.cmd_run``) is the part ``pai edh run`` and ``pai edh runs`` call:
``entry_readiness``, ``build_job_form``, ``submit_job``, ``list_jobs`` and ``cancel_job``. Failures are
``pai.edh.cmd_batch.BatchFailure`` with the exit codes of ``pai.edh.output`` (2 usage, 3 auth, 4 not found or not
ready, 5 EDH error, 6 timeout, 7 transport, 8 conflict); the client's own errors (not logged in, token scope, the
feature flag) propagate unchanged.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

from pai.edh import cmd_batch as batch
from pai.edh.client import EdhAuthError, EdhConflict, EdhError, EdhFeatureUnavailable, EdhNotLoggedIn

BatchFailure = batch.BatchFailure
EXIT_USAGE = batch.EXIT_USAGE
EXIT_AUTH = batch.EXIT_AUTH
EXIT_NOT_FOUND = batch.EXIT_NOT_FOUND
EXIT_EDH = batch.EXIT_EDH
EXIT_TIMEOUT = batch.EXIT_TIMEOUT
EXIT_TRANSPORT = batch.EXIT_TRANSPORT
EXIT_CONFLICT = batch.EXIT_CONFLICT

API = "/api/containers/eks"
ECR_PATH = "/api/containers/ecr/repository"
JOB_PATH = f"{API}/job"
JOBS_PATH = f"{API}/jobs"
CLUSTERS_PATH = f"{API}/list_clusters"

DEFAULT_NAMESPACE = "edh-jobs"
SERVICE_ACCOUNT = "pai-edh-job"
POOL_LABEL = "pai.edh/pool"
PROFILE_LABEL = "pai.edh/profile"
GPU_RESOURCE = "nvidia.com/gpu"
INSTANCE_TYPE_LABEL = "node.kubernetes.io/instance-type"
MIN_KUBERNETES = (1, 36)          # the front door's MutatingAdmissionPolicy is stable and enabled from 1.36
MIN_TIMEOUT_SECONDS = 60          # the front door refuses PAI_EDH_TIMEOUT_SECONDS below 60
MAX_TIMEOUT_SECONDS = 86400
ENV_BUDGET_BYTES = 4096           # the largest envVars JSON sent (EDH logs the form; keep it small)
PENDING_HINT_SECONDS = 600

# The front door's job-name rule: 1 to 51 characters, lowercase letters, digits and '-' (no dots), so pod names
# (the job name plus a 6-character suffix) stay within 63 characters. It is also the run-id rule of the catalog.
JOB_NAME_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,49}[a-z0-9])?$")
MAX_JOB_NAME = 51
NAMESPACE_RE = re.compile(r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")
CLUSTER_RE = re.compile(r"^[0-9A-Za-z][A-Za-z0-9_-]{0,99}$")          # EKS cluster names
PROFILE_RE = re.compile(r"^[a-z][a-z0-9-]{1,30}[a-z0-9]$")
# Kubernetes label values: at most 63 characters, alphanumeric at both ends. EDH writes the user name into the
# edh_JobOwner label, so a user name that ends with '.', '_' or '-' makes every EKS submission fail.
LABEL_VALUE_RE = re.compile(r"^(?:[A-Za-z0-9](?:[-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?)$")
ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,254}$")
INSTANCE_TYPE_RE = re.compile(r"^[a-z][a-z0-9-]*\.[a-z0-9]+$")
_REGISTRY_REGION = re.compile(r"^[0-9]{12}\.dkr\.ecr\.([a-z0-9-]+)\.amazonaws\.com(?:\.cn)?/")
_SUBMITTED = re.compile(r"Job (\S+) submitted successfully")
_EXIT_CODE = re.compile(r"exit code (\d{1,3})\b")
_REQUEST_ID = re.compile(r"\s*\(Request ID:\s*[0-9A-Fa-f-]{36}\)\s*")
_HEADERS = re.compile(r"HTTP response headers:[^\n]*\n?")

# Form fields EDH's submit reads; nothing else is ever sent. Owner fields are refused: EDH takes the owner from
# the authenticated token.
FORM_FIELDS = ("image_uri", "eks_cluster", "namespace", "job_name", "cpu", "memory", "gpu", "instance_type",
               "overrideCommands", "overrideArgs", "envVars")
NEVER_SENT = frozenset({"on_behalf_of", "owner", "user", "labels", "service_account", "serviceAccountName"})
# Environment names the front door writes itself (a user value would be dropped) and the reserved prefixes it
# drops unless a profile allows the name.
POLICY_ENV = frozenset({"AWS_REGION", "AWS_DEFAULT_REGION", "PAI_EDH_PROFILE", "PAI_BACKEND", "PAI_EDH_JOB",
                        "PAI_EDH_OWNER", "PAI_EDH_JOB_UID"})
RESERVED_PREFIXES = ("AWS_", "NVIDIA_", "PAI_")
SUCCESS_CONDITIONS = ("Complete", "SuccessCriteriaMet")
FAILURE_CONDITIONS = ("Failed", "FailureTarget")
STATES = ("Pending", "Starting", "Running", "Succeeded", "Failed")
FINAL_STATES = ("Succeeded", "Failed")


# =============================================================================================================
# Patch points (tests replace these)
# =============================================================================================================

def _now() -> datetime:
    return datetime.now(timezone.utc)


def aws_session(settings, region: str | None):
    """A boto3 session with the caller's own AWS credentials, or None (reads only: logs, cluster versions)."""
    return batch.aws_session(settings, region)


# =============================================================================================================
# Small helpers
# =============================================================================================================

def _snake(key: Any) -> str:
    return re.sub(r"(?<=[a-z0-9])([A-Z])", r"_\1", str(key)).lower()


def _record(value: Any) -> dict:
    """A settings record with snake_case keys (keys starting with '_' are notes and are skipped)."""
    if isinstance(value, str):
        try:
            value = json.loads(value) if value.strip() else None
        except ValueError:
            return {}
    if not isinstance(value, Mapping):
        return {}
    return {_snake(k): v for k, v in value.items() if not str(k).startswith("_")}


def _int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return int(number) if number.is_integer() else None


def _number(value: Any) -> int | float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return int(number) if number.is_integer() else number


def _text(value: Any) -> str | None:
    if value is None or isinstance(value, (bool, Mapping, list, tuple)):
        return None
    value = str(value).strip()
    return value or None


def _bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in ("true", "false"):
        return value.strip().lower() == "true"
    return None


def _scrub(text: Any) -> str:
    return batch._scrub(text)


def parse_time(value: Any) -> datetime | None:
    """A timestamp from EDH's listing (``2026-12-18 09:12:05+00:00``) or ISO 8601; None when absent."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def iso(value: datetime | None) -> str | None:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if isinstance(value, datetime) else None


def version_tuple(version: Any) -> tuple | None:
    """``(1, 36)`` for "1.36", "v1.36" or "1.36.2-eks-1"; None when it is not a Kubernetes version."""
    match = re.match(r"^v?(\d+)\.(\d+)", str(version or "").strip())
    return (int(match.group(1)), int(match.group(2))) if match else None


def supports_front_door(version: Any) -> bool | None:
    """True at Kubernetes 1.36 or later, False below, None when the version is unknown."""
    parsed = version_tuple(version)
    return None if parsed is None else parsed >= MIN_KUBERNETES


def registry_region(image: Any) -> str | None:
    """The Region of an ECR image URI (``<account>.dkr.ecr.<region>.amazonaws.com/...``), else None."""
    match = _REGISTRY_REGION.match(str(image or ""))
    return match.group(1) if match else None


def image_path(image: Any) -> str:
    """An image reference without its registry host (the host carries the account id)."""
    text = str(image or "").strip()
    first, sep, rest = text.partition("/")
    if sep and ("." in first or ":" in first or first == "localhost"):
        return rest
    return text


def repository_of(image: Any) -> str:
    """The repository of an image reference, without registry host, tag or digest."""
    path = image_path(image)
    path = path.split("@", 1)[0]
    head, sep, tail = path.rpartition(":")
    return head if sep and "/" not in tail else path


# =============================================================================================================
# Validation (shared by the CLI, the catalog and the form builder)
# =============================================================================================================

def namespace_problem(namespace: Any) -> str | None:
    """Why a namespace may not be sent, or None. EDH's own default ``default`` is never used."""
    text = str(namespace or "").strip()
    if not text:
        return "the namespace is empty; EDH would use its default namespace \"default\""
    if text == "default" or text.startswith("kube-") or text.startswith("osmo"):
        return (f"namespace {text!r} is not an EDH job namespace: EDH jobs run only in the front door's namespace "
                f"(default {DEFAULT_NAMESPACE}), never in default, kube-* or osmo*")
    if not NAMESPACE_RE.match(text):
        return f"namespace {text!r} is not a Kubernetes namespace name"
    return None


def check_namespace(namespace: Any) -> str:
    problem = namespace_problem(namespace)
    if problem:
        raise BatchFailure(EXIT_USAGE, problem, hint=f"The PAI EKS front door's namespace is {DEFAULT_NAMESPACE} "
                                                     "unless the PAI administrator chose another one (edh.eks).")
    return str(namespace).strip()


def check_job_name(name: Any, flag: str = "--name") -> str:
    text = str(name or "")
    if not JOB_NAME_RE.match(text):
        raise BatchFailure(EXIT_USAGE, f"{flag} {text!r}: job names have 1 to {MAX_JOB_NAME} characters, lowercase "
                                       "letters, digits and '-', starting and ending with a letter or digit (no dots)")
    return text


def check_cluster_name(name: Any) -> str:
    text = str(name or "")
    if not CLUSTER_RE.match(text):
        raise BatchFailure(EXIT_USAGE, f"{text!r} is not an EKS cluster name")
    return text


def user_label_problem(user: Any) -> str | None:
    """Why EDH cannot label a Job with this user name (every EKS submission would fail), or None."""
    if not user:
        return None
    if LABEL_VALUE_RE.match(str(user)):
        return None
    return (f'your EDH user name "{user}" is not a valid Kubernetes label value, which EDH needs for every EKS job; '
            "ask whoever administers EDH users for a name that starts and ends with a letter or digit")


def check_user_label(user: Any) -> None:
    problem = user_label_problem(user)
    if problem:
        raise BatchFailure(EXIT_USAGE, problem)


def secret_problem(name: str, value: str) -> str | None:
    if batch._SECRET_NAME.search(name) or batch._SECRET_VALUE.search(value or ""):
        return (f"{name}: looks like a secret. EDH logs every environment value of an EKS submission and shows it "
                "in the job description; secrets never travel there")
    return None


def default_job_name(base: str, user: str | None, now: datetime | None = None) -> str:
    """``<base>-<user>-<yymmdd>-<hhmmss>`` (UTC), sanitized to the job-name rule (at most 51 characters): lowercase,
    every other character becomes '-', and long parts are shortened (the user name keeps at least 8 characters)."""
    stamp = (now or _now()).astimezone(timezone.utc).strftime("%y%m%d-%H%M%S")

    def clean(text: Any) -> str:
        return re.sub(r"-{2,}", "-", re.sub(r"[^a-z0-9-]", "-", str(text or "").lower())).strip("-")

    room = MAX_JOB_NAME - len(stamp) - 1
    base_part, user_part = clean(base) or "job", clean(user)
    if user_part:
        keep_user = min(len(user_part), max(8, room - len(base_part) - 1))
        base_part = base_part[:max(1, room - keep_user - 1)].strip("-") or "job"
        user_part = user_part[:room - len(base_part) - 1].strip("-")
    head = f"{base_part}-{user_part}" if user_part else base_part[:room].strip("-")
    return f"{head or 'job'}-{stamp}"


# =============================================================================================================
# The team's settings (edh.eks)
# =============================================================================================================

@dataclass
class Profile:
    """A job profile of a front door: the exact image and the job shape the admission policies apply."""

    id: str
    image: str | None = None
    tag_uri: str | None = None
    gpus: int | None = None
    cpu: Any = None
    memory_gib: Any = None
    pool: str | None = None
    max_runtime_s: int | None = None
    default_runtime_s: int | None = None
    allowed_env: tuple | None = None        # None: not recorded (then unknown names are warned about, not refused)
    allow_command: bool = False
    allow_unlisted_env: bool = False
    contract: str | None = None
    marker: str | None = None
    digest: str | None = None

    def matches_image(self, ref: str) -> bool:
        """True when ``ref`` (with or without registry host; tag, digest or bare repository) names this image."""
        want = image_path(ref)
        if not want:
            return False
        exact = {image_path(u) for u in (self.image, self.tag_uri) if u}
        if want in exact:
            return True
        if "@" not in want and ":" not in want.rsplit("/", 1)[-1]:
            return bool(self.image) and repository_of(self.image) == want
        return False


@dataclass
class ClusterRecord:
    """What the team's settings say about one exposed cluster (from its front door's metadata)."""

    name: str
    namespace: str = DEFAULT_NAMESPACE
    kubernetes_version: str | None = None
    ready: bool | None = None
    pools: dict = field(default_factory=dict)       # name -> {"instance_types", "gpus_per_node", "max_nodes"}
    limits: dict = field(default_factory=dict)      # max_cpu, max_memory_gib, max_job_seconds, job_ttl_seconds
    quota_gpus: int | None = None
    outputs_bucket: str | None = None
    records: str | None = None
    log_group: str | None = None
    log_stream_prefix: str | None = None
    region: str | None = None
    profiles: dict = field(default_factory=dict)    # id -> Profile
    problem: str | None = None                      # a record that cannot be used, and why

    def pool_types(self, pool: str | None) -> list:
        info = self.pools.get(pool or "") or {}
        return list(info.get("instance_types") or [])

    def gpus_per_node(self, pool: str | None) -> int | None:
        return _int((self.pools.get(pool or "") or {}).get("gpus_per_node"))

    @property
    def disabled(self) -> bool:
        return self.quota_gpus == 0

    @property
    def unsupported(self) -> bool:
        return supports_front_door(self.kubernetes_version) is False

    def profile_region(self, profile: Profile | None) -> str | None:
        return self.region or (registry_region(profile.image) if profile is not None else None)


@dataclass
class Team:
    clusters: dict                         # name -> ClusterRecord
    default_cluster: str | None = None
    namespace: str | None = None

    @property
    def configured(self) -> bool:
        return bool(self.clusters)

    def namespaces(self) -> list:
        found = sorted({c.namespace for c in self.clusters.values() if not c.problem})
        return found or [self.namespace or DEFAULT_NAMESPACE]

    def any_cluster_name(self) -> str | None:
        if self.default_cluster and self.default_cluster in self.clusters:
            return self.default_cluster
        return min(self.clusters) if self.clusters else None


def _strings(value: Any) -> list:
    if isinstance(value, str):
        value = [v for v in re.split(r"[\s,]+", value) if v]
    if not isinstance(value, (list, tuple)):
        return []
    return [str(v).strip() for v in value if isinstance(v, (str, int)) and str(v).strip()]


def _profile(pid: str, value: Any) -> Profile:
    rec = _record(value)
    allowed = rec.get("allowed_env")
    return Profile(
        id=pid, image=_text(rec.get("image")), tag_uri=_text(rec.get("tag_uri")), gpus=_int(rec.get("gpus")),
        cpu=_number(rec.get("cpu")), memory_gib=_number(rec.get("memory_gib")), pool=_text(rec.get("pool")),
        max_runtime_s=_int(rec.get("max_runtime_s")), default_runtime_s=_int(rec.get("default_runtime_s")),
        allowed_env=tuple(_strings(allowed)) if allowed is not None else None,
        allow_command=bool(_bool(rec.get("allow_command"))),
        allow_unlisted_env=bool(_bool(rec.get("allow_unlisted_env"))),
        contract=_text(rec.get("contract")), marker=_text(rec.get("marker") or rec.get("catalog_marker")),
        digest=_text(rec.get("catalog_digest") or rec.get("digest")))


def _pools(value: Any) -> dict:
    pools = {}
    for name, info in (value.items() if isinstance(value, Mapping) else ()):
        if isinstance(info, (list, tuple, str)):          # {"gpu": ["g6e.4xlarge"]}
            pools[str(name)] = {"instance_types": _strings(info), "gpus_per_node": None, "max_nodes": None}
            continue
        rec = _record(info)
        pools[str(name)] = {"instance_types": _strings(rec.get("instance_types")),
                            "gpus_per_node": _int(rec.get("gpus_per_node")), "max_nodes": _int(rec.get("max_nodes"))}
    return pools


def cluster_record(name: str, value: Any, team_namespace: str | None = None) -> ClusterRecord:
    rec = _record(value)
    namespace = _text(rec.get("namespace")) or team_namespace or DEFAULT_NAMESPACE
    profiles_raw = rec.get("profiles")
    profiles = {}
    if isinstance(profiles_raw, Mapping):
        profiles = {str(pid): _profile(str(pid), p) for pid, p in profiles_raw.items() if not str(pid).startswith("_")}
    elif isinstance(profiles_raw, (list, tuple)):          # a list of profile ids, without their images
        profiles = {pid: Profile(id=pid) for pid in _strings(profiles_raw)}
    limits = {k: _number(v) for k, v in _record(rec.get("limits")).items()}
    quota = _record(rec.get("quota"))
    outputs = _record(rec.get("outputs"))
    record = ClusterRecord(
        name=name, namespace=namespace, kubernetes_version=_text(rec.get("kubernetes_version")),
        ready=_bool(rec.get("ready")), pools=_pools(rec.get("pools")), limits=limits,
        quota_gpus=_int(quota.get("gpus")) if quota else _int(rec.get("quota_gpus")),
        outputs_bucket=_text(outputs.get("bucket")) or _text(rec.get("outputs_bucket")),
        records=_text(rec.get("records")), log_group=_text(rec.get("log_group")),
        log_stream_prefix=_text(rec.get("log_stream_prefix")), region=_text(rec.get("region")), profiles=profiles)
    if not CLUSTER_RE.match(name):
        record.problem = f"edh.eks.clusters: {name!r} is not an EKS cluster name"
    elif namespace_problem(namespace):
        record.problem = f"edh.eks.clusters.{name}.namespace: {namespace_problem(namespace)}"
    return record


def team_settings(settings) -> Team:
    """The team's EKS settings (``edh.eks``); empty when the team has none."""
    block = _record(getattr(settings, "eks", None))
    namespace = _text(block.get("namespace"))
    clusters_raw = block.get("clusters")
    clusters = {}
    if isinstance(clusters_raw, Mapping):
        for name, value in clusters_raw.items():
            if not str(name).startswith("_"):
                clusters[str(name)] = cluster_record(str(name), value, namespace)
    elif isinstance(clusters_raw, (list, tuple)):            # a list of records that carry their own name
        for value in clusters_raw:
            rec = _record(value)
            name = _text(rec.get("cluster") or rec.get("name"))
            if name:
                clusters[name] = cluster_record(name, value, namespace)
    default = _text(block.get("default_cluster"))
    return Team(clusters=clusters, default_cluster=default if default in clusters else None, namespace=namespace)


def team_record(metadata: Mapping) -> dict:
    """The record for ``edh.eks.clusters.<cluster>`` (camelCase, for config.json) from a front door's metadata
    (``/<project>/edh/eks/<cluster>``). Only what the CLI reads: no role ARN, no secret."""
    meta = _record(metadata)
    pools = {}
    for name, info in _pools(meta.get("pools")).items():
        pools[name] = {"instanceTypes": info["instance_types"], "gpusPerNode": info["gpus_per_node"],
                       "maxNodes": info["max_nodes"]}
    limits = _record(meta.get("limits"))
    quota = _record(meta.get("quota"))
    outputs = _record(meta.get("outputs"))
    profiles = {}
    raw_profiles = meta.get("profiles") if isinstance(meta.get("profiles"), Mapping) else {}
    for pid, value in sorted(raw_profiles.items()):
        p = _profile(str(pid), value)
        item = {"image": p.image, "tagUri": p.tag_uri, "gpus": p.gpus, "cpu": p.cpu, "memoryGib": p.memory_gib,
                "pool": p.pool, "maxRuntimeS": p.max_runtime_s, "defaultRuntimeS": p.default_runtime_s,
                "allowedEnv": list(p.allowed_env) if p.allowed_env is not None else None,
                "allowCommand": p.allow_command, "allowUnlistedEnv": p.allow_unlisted_env, "contract": p.contract,
                "marker": p.marker, "catalogDigest": p.digest}
        profiles[str(pid)] = {k: v for k, v in item.items() if v is not None}
    record = {
        "namespace": _text(meta.get("namespace")) or DEFAULT_NAMESPACE,
        "kubernetesVersion": _text(meta.get("kubernetes_version")),
        "ready": _bool(meta.get("ready")),
        "pools": pools,
        "limits": {k: v for k, v in {"maxCpu": _number(limits.get("max_cpu")),
                                     "maxMemoryGib": _number(limits.get("max_memory_gib")),
                                     "maxJobSeconds": _int(limits.get("max_job_seconds")),
                                     "jobTtlSeconds": _int(limits.get("job_ttl_seconds"))}.items() if v is not None},
        "quota": {"gpus": _int(quota.get("gpus"))} if _int(quota.get("gpus")) is not None else {},
        "outputs": {k: v for k, v in {"bucket": _text(outputs.get("bucket")),
                                      "prefix": _text(outputs.get("prefix"))}.items() if v},
        "logGroup": _text(meta.get("log_group")),
        "logStreamPrefix": _text(meta.get("log_stream_prefix")),
        "profiles": profiles,
    }
    return {k: v for k, v in record.items() if v not in (None, {}, [])}


def team_block(metadatas: Iterable[Mapping], default_cluster: str | None = None) -> dict:
    """The whole ``edh.eks`` block from the front doors' metadata (each with its ``cluster`` name)."""
    clusters = {}
    for meta in metadatas:
        name = _text(_record(meta).get("cluster"))
        if name and CLUSTER_RE.match(name):
            clusters[name] = team_record(meta)
    block: dict = {"clusters": dict(sorted(clusters.items()))}
    if default_cluster in clusters:
        block = {"defaultCluster": default_cluster, **block}
    elif len(clusters) == 1:
        block = {"defaultCluster": next(iter(clusters)), **block}
    return block


# =============================================================================================================
# EDH reads
# =============================================================================================================

def visible_clusters(client) -> list:
    """The EKS clusters EDH shows for this EDH cluster (tagged visible); one GET, never with a query."""
    reply = client.request("GET", CLUSTERS_PATH)
    if reply is None:
        return []
    if not isinstance(reply, list):
        raise BatchFailure(EXIT_EDH, "unexpected EDH reply for the EKS clusters: expected a list of names", stage="edh")
    return sorted({str(n) for n in reply if isinstance(n, str) and CLUSTER_RE.match(n)})


def _jobs_reply(client, cluster_param: str, namespace: str) -> dict:
    reply = client.request("GET", JOBS_PATH, params={"cluster": cluster_param, "namespace": namespace})
    if reply in (None, "", []):
        return {}
    if not isinstance(reply, Mapping):
        raise BatchFailure(EXIT_EDH, "unexpected EDH reply for the EKS jobs: expected an object keyed by job UID",
                           stage="edh")
    return dict(reply)


def _get(obj: Any, *path: str) -> Any:
    for key in path:
        if not isinstance(obj, Mapping):
            return None
        obj = obj.get(key)
    return obj


def _container(job: Mapping) -> dict:
    containers = _get(job, "spec", "template", "spec", "containers")
    first = containers[0] if isinstance(containers, list) and containers else None
    return first if isinstance(first, Mapping) else {}


def _env_value(container: Mapping, name: str) -> str | None:
    for item in container.get("env") or []:
        if isinstance(item, Mapping) and item.get("name") == name and isinstance(item.get("value"), str):
            return item["value"]
    return None


def _quantity_int(value: Any) -> int | None:
    return _int(str(value).strip()) if value is not None and re.fullmatch(r"\s*\d+\s*", str(value)) else None


def derive_state(job: Mapping) -> tuple:
    """``(state, reason, message)`` of a Job from EDH's listing.

    ``Complete`` or ``SuccessCriteriaMet`` gives Succeeded; ``Failed`` or ``FailureTarget`` gives Failed (with the
    condition's reason, for example ``DeadlineExceeded``); otherwise a Job with an active pod is Running when a pod
    is ready, Starting when its pod has an address (scheduled, pulling the image) and Pending when it has none yet
    (waiting for a node); a Job without an active pod is Pending.
    """
    status = job.get("status") if isinstance(job.get("status"), Mapping) else {}
    conditions = [c for c in status.get("conditions") or [] if isinstance(c, Mapping)
                  and str(c.get("status") or "").lower() == "true"]
    for c in conditions:
        if c.get("type") in FAILURE_CONDITIONS:
            return "Failed", _text(c.get("reason")), _text(c.get("message"))
    for c in conditions:
        if c.get("type") in SUCCESS_CONDITIONS:
            return "Succeeded", _text(c.get("reason")), _text(c.get("message"))
    if _bool(_get(job, "spec", "suspend")):
        return "Pending", "Suspended", None
    active = _int(status.get("active")) or 0
    ready = status.get("ready")
    if active > 0:
        if ready is None:
            return ("Running" if job.get("pod_ips") else "Pending"), None, None
        if (_int(ready) or 0) > 0:
            return "Running", None, None
        return ("Starting" if job.get("pod_ips") else "Pending"), None, None
    return "Pending", None, None


def failure_kind(reason: str | None, message: str | None) -> tuple:
    """``(kind, exit_code)`` of a failed Job (``error.kind`` of ``pai edh run``)."""
    match = _EXIT_CODE.search(message or "")
    code = int(match.group(1)) if match else None
    if reason == "DeadlineExceeded":
        return "deadline", code
    if code == 64:
        return "run-id-conflict", code
    if code == 124:
        return "timeout", code
    if code == 137:
        return "oom", code
    return "exit-code", code


def shape_problems(view: Mapping, gpus: int | None = None) -> list:
    """What of the front door's job shape a listed Job (a ``job_view``) lacks; empty when the admission policies
    completed it: a GPU limit (of ``gpus`` when given), no GPU node selector, the job service account, the EDH node
    pool and a deadline."""
    problems = []
    if not view.get("gpus"):
        problems.append("no nvidia.com/gpu limit")
    elif gpus is not None and view.get("gpus") != gpus:
        problems.append(f"{view.get('gpus')} GPU(s) instead of {gpus}")
    if view.get("gpu_selector"):
        problems.append("EDH's GPU node selector is still set")
    if view.get("service_account") != SERVICE_ACCOUNT:
        problems.append(f"service account {view.get('service_account') or 'default'} instead of {SERVICE_ACCOUNT}")
    if not view.get("pool"):
        problems.append("no EDH node pool")
    if not view.get("deadline_seconds"):
        problems.append("no deadline")
    return problems


def job_view(item: Mapping, namespace: str | None = None) -> dict:
    """Allow-listed projection of one Job of EDH's listing; environment values are never included."""
    meta = item.get("metadata") if isinstance(item.get("metadata"), Mapping) else {}
    labels = meta.get("labels") if isinstance(meta.get("labels"), Mapping) else {}
    template_labels = _get(item, "spec", "template", "metadata", "labels") or {}
    pod = _get(item, "spec", "template", "spec") or {}
    container = _container(item)
    resources = container.get("resources") if isinstance(container.get("resources"), Mapping) else {}
    limits = resources.get("limits") if isinstance(resources.get("limits"), Mapping) else {}
    selector = pod.get("node_selector") if isinstance(pod.get("node_selector"), Mapping) else {}
    status = item.get("status") if isinstance(item.get("status"), Mapping) else {}
    state, reason, message = derive_state(item)
    if state == "Failed":
        kind, exit_code = failure_kind(reason, message)
    else:
        kind, exit_code = None, (0 if state == "Succeeded" else None)
    created = parse_time(meta.get("creation_timestamp"))
    started = parse_time(status.get("start_time"))
    finished = parse_time(status.get("completion_time"))
    conditions = []
    for c in status.get("conditions") or []:
        if isinstance(c, Mapping):
            conditions.append({"type": _text(c.get("type")), "status": _text(c.get("status")),
                               "reason": _text(c.get("reason")),
                               "message": _scrub(c.get("message") or "")[:300] or None,
                               "at": iso(parse_time(c.get("last_transition_time")))})
            terminal = c.get("type") in SUCCESS_CONDITIONS + FAILURE_CONDITIONS
            if finished is None and state in FINAL_STATES and terminal:
                finished = parse_time(c.get("last_transition_time"))
    end = finished or (_now() if started else None)
    profile = (template_labels.get(PROFILE_LABEL) if isinstance(template_labels, Mapping) else None) \
        or _env_value(container, "PAI_EDH_PROFILE")
    gpus = _quantity_int(limits.get(GPU_RESOURCE)) if limits else None
    return {
        "name": _text(meta.get("name")),
        "uid": _text(meta.get("uid")),
        "cluster": _text(item.get("eks_cluster")),
        "namespace": _text(meta.get("namespace")) or namespace,
        "owner": _text(labels.get("edh_JobOwner")),
        "edh_cluster_id": _text(labels.get("edh_ClusterId")),
        "profile": _text(profile),
        "state": state,
        "reason": reason,
        "message": _scrub(message)[:300] if message else None,
        "kind": kind,
        "exit_code": exit_code,
        "created_at": iso(created),
        "started_at": iso(started),
        "completed_at": iso(finished),
        "duration_seconds": max(0, int((end - started).total_seconds())) if started and end else None,
        "image": _text(container.get("image")),
        "gpus": gpus,
        "gpu_selector": _text(selector.get(GPU_RESOURCE)),
        "cpu": _text(limits.get("cpu")),
        "memory": _text(limits.get("memory")),
        "service_account": _text(pod.get("service_account_name")),
        "pool": _text(selector.get(POOL_LABEL)),
        "instance_type": _text(selector.get(INSTANCE_TYPE_LABEL)),
        "deadline_seconds": _int(_get(item, "spec", "active_deadline_seconds")),
        "ttl_seconds": _int(_get(item, "spec", "ttl_seconds_after_finished")),
        "active": _int(status.get("active")) or 0,
        "ready": _int(status.get("ready")),
        "succeeded": _int(status.get("succeeded")) or 0,
        "failed": _int(status.get("failed")) or 0,
        "pod_ips": [str(ip) for ip in item.get("pod_ips") or [] if isinstance(ip, str)],
        "conditions": conditions,
        "env_keys": sorted({str(e.get("name")) for e in container.get("env") or []
                            if isinstance(e, Mapping) and e.get("name")}),
    }


def own_jobs(client, settings, *, namespace: str | None = None, cluster_param: str | None = None,
             team: Team | None = None) -> list:
    """The caller's Jobs, one GET per namespace (deduplicated by UID), newest first."""
    team = team if team is not None else team_settings(settings)
    namespaces = [check_namespace(namespace)] if namespace else team.namespaces()
    cluster_param = cluster_param or team.any_cluster_name()
    if not cluster_param:
        visible = visible_clusters(client)
        if not visible:
            return []  # EDH lists Jobs on visible clusters only
        cluster_param = visible[0]
    found: dict = {}
    for ns in namespaces:
        for uid, item in _jobs_reply(client, cluster_param, ns).items():
            if isinstance(item, Mapping):
                view = job_view(item, ns)
                key = view["uid"] or str(uid) or f"{view['cluster']}/{view['namespace']}/{view['name']}"
                found[key] = view
    return sorted(found.values(), key=lambda j: (j["created_at"] or "", j["name"] or ""), reverse=True)


def find_job(jobs: list, name: str, cluster: str | None = None) -> dict | None:
    matches = [j for j in jobs if j.get("name") == name and (cluster is None or j.get("cluster") == cluster)]
    if len(matches) > 1:
        where = ", ".join(sorted(str(j.get("cluster")) for j in matches))
        raise BatchFailure(EXIT_USAGE, f"several of your EKS jobs are named {name} (clusters {where}): pass --cluster")
    return matches[0] if matches else None


def _quiet_lookup(client, settings, name: str, cluster: str | None, namespace: str) -> dict | None:
    """The caller's job with this name, or None also when EDH cannot be asked (a lookup never hides a result)."""
    try:
        return find_job(own_jobs(client, settings, namespace=namespace, cluster_param=cluster), name, cluster)
    except Exception:  # noqa: BLE001 - best effort after a submit or a failed delete
        return None


# =============================================================================================================
# Error mapping
# =============================================================================================================

def kubernetes_reply(text: Any) -> dict:
    """``{"code", "reason", "message", "kind"}`` of the Kubernetes answer that EDH embeds in its error text."""
    text = str(text or "")
    found: dict = {}
    head = re.search(r"Error: \((\d{3})\)\s*Reason: ([^\n]+)", text)
    if head:
        found = {"code": int(head.group(1)), "reason": head.group(2).strip(), "message": None}
    start = text.find("HTTP response body:")
    if start >= 0:
        brace = text.find("{", start)
        if brace >= 0:
            try:
                body, _ = json.JSONDecoder().raw_decode(text[brace:])
            except ValueError:
                body = None
            if isinstance(body, Mapping):
                found.setdefault("code", _int(body.get("code")))
                found["reason"] = _text(body.get("reason")) or found.get("reason")
                found["message"] = _text(body.get("message"))
                details = body.get("details") if isinstance(body.get("details"), Mapping) else {}
                found["kind"] = _text(details.get("kind"))
    return found


def _policy_message(message: str | None) -> str | None:
    if not message:
        return None
    match = re.search(r"denied request: (.+)$", message, re.S)
    return (match.group(1) if match else message).strip()


def _edh_text(exc) -> str:
    text = getattr(exc, "message", None) or str(exc)
    text = _HEADERS.sub("", _REQUEST_ID.sub(" ", str(text)))
    return re.sub(r"\s+", " ", text).strip()


_FEATURE_HINT = ("Your EDH user may not use EDH's Amazon EKS pages: the CONTAINERS_MANAGEMENT_EKS feature is off or "
                 "restricted on this EDH cluster. Whoever did the one-time setup checks its overlays under "
                 "/edh/<cluster_id>/configuration/FeatureFlags/CONTAINERS_MANAGEMENT_EKS/; on a PAI-dedicated "
                 "cluster the feature stays on for every user.")
_SCOPE_HINT = ("Sign in again with `pai edh login`: it creates a token with the current scope, which includes the "
               "EKS paths (a token made before them cannot call them).")


def failure(exc: BaseException, *, cluster: str | None = None, namespace: str | None = None,
            name: str | None = None) -> BatchFailure | None:
    """Map an exception of an EKS call to a BatchFailure with an EKS hint (None: not one of ours)."""
    mapped = batch._edh_failure(exc)
    if mapped is None or not isinstance(exc, EdhError):
        return mapped
    if isinstance(exc, EdhFeatureUnavailable):
        mapped.hint = _FEATURE_HINT
        return mapped
    if isinstance(exc, EdhNotLoggedIn):
        mapped.hint = "Sign in once with `pai edh login`."
        return mapped
    if isinstance(exc, EdhAuthError):
        mapped.hint = _SCOPE_HINT
        return mapped
    text = _edh_text(exc)
    k8s = kubernetes_reply(getattr(exc, "message", ""))
    k8s_message = _scrub(k8s.get("message") or "")
    where = f" on cluster {cluster}" if cluster else ""
    lowered = (text + " " + k8s_message).lower()
    if "exceeded quota" in lowered:
        mapped.exit_code = EXIT_EDH
        mapped.message = (f"the EKS front door{where} refused the job: the namespace quota is used up"
                          + (f" ({k8s_message})" if k8s_message else ""))
        mapped.hint = ("Wait until running jobs end (finished jobs count until their retention time ends), or ask the "
                       "PAI administrator to raise the front door's quota in edh-on-aws/eks.")
    elif "denied request" in lowered:
        mapped.exit_code = EXIT_EDH
        mapped.message = f"the EKS front door{where} refused the job: {_policy_message(k8s_message) or text}"
        mapped.hint = ("Change what the message names. `pai edh eks clusters` lists the cluster's job profiles; for a "
                       "catalog entry `pai edh run <entry>` sends the right values.")
    elif k8s.get("code") == 422 and k8s_message:
        mapped.exit_code = EXIT_EDH
        mapped.message = f"Kubernetes{where} refused the job: {k8s_message}"
    elif isinstance(exc, EdhConflict) or k8s.get("code") == 409 or "already exists" in lowered:
        mapped.exit_code = EXIT_CONFLICT
        mapped.message = f"a job named {name or '<name>'} already exists{where} in namespace {namespace or '?'}"
        mapped.hint = "Choose another --name: a job name is unique in its namespace for as long as the job exists."
    elif "is unreachable" in lowered:
        mapped.exit_code = EXIT_EDH
        mapped.message = text
        mapped.hint = ("EDH's controller cannot reach the cluster's API endpoint (its security group rule, the private "
                       "endpoint, or the cluster is no longer tagged visible). One unreachable visible cluster also "
                       "fails every EKS listing. Ask the PAI administrator (pai edh doctor --aws).")
    elif k8s.get("code") == 404 and k8s.get("kind") == "namespaces":
        mapped.exit_code = EXIT_NOT_FOUND
        mapped.message = f"the front door's namespace {namespace or '?'} does not exist{where}"
        mapped.hint = "The PAI administrator applies edh-on-aws/eks for this cluster."
    elif "unauthorized: verify if the iam role" in lowered or k8s.get("code") in (401, 403):
        mapped.exit_code = EXIT_EDH
        mapped.message = (f"EDH's controller may not use namespace {namespace or '?'}{where}"
                          + (f": {k8s_message}" if k8s_message else ""))
        mapped.hint = ("The front door's access entry or its namespace role is missing, or this is not the front "
                       "door's namespace. The PAI administrator checks edh-on-aws/eks for this cluster "
                       "(pai edh doctor --aws).")
    else:
        mapped.message = text
    return mapped


def _raise_mapped(exc: BaseException, **where) -> None:
    mapped = failure(exc, **where)
    if mapped is None:
        raise exc
    raise mapped from None


# =============================================================================================================
# The interface pai edh run calls (EKS_INTERFACE)
# =============================================================================================================

def _ready_state(record: ClusterRecord, profile: Profile, want: Mapping) -> tuple:
    """``(state, reason, fix)`` of one profile on one visible, approved cluster."""
    admin = "The PAI administrator"
    if record.problem:
        return "not-deployed", record.problem, "Fix the team's edh.eks settings, or run pai edh init --refresh."
    if record.unsupported:
        return ("not-deployed", f"cluster {record.name} runs Kubernetes {record.kubernetes_version}; the EKS front "
                                "door needs 1.36 or later",
                f"{admin} upgrades the cluster in its own root, then re-applies edh-on-aws/eks.")
    if record.ready is False:
        return ("not-deployed", f"the EKS front door of cluster {record.name} is not ready",
                f"{admin} applies edh-on-aws/eks for {record.name}; then pai edh init --refresh.")
    if record.disabled:
        return ("disabled", f"the EKS front door of cluster {record.name} is switched off (GPU quota 0)",
                f"{admin} raises the quota in edh-on-aws/eks when jobs may run again.")
    if not profile.image:
        return ("not-deployed", f"the team settings record profile {profile.id} on {record.name} without its image",
                "Run pai edh init --refresh (it records the front door's profiles).")
    gpus = _int(want.get("gpus"))
    if gpus is not None and profile.gpus is not None and gpus != profile.gpus:
        return ("not-deployed", f"profile {profile.id} on {record.name} runs {profile.gpus} GPU(s); this checkout's "
                                f"entry needs {gpus}",
                f"{admin} re-applies edh-on-aws/eks for {record.name} from the current catalog; then pai edh init "
                "--refresh.")
    marker, digest = _text(want.get("marker")), _text(want.get("digest"))
    drift = (profile.marker and marker and profile.marker != marker) or \
        (profile.digest and digest and profile.digest != digest)
    pool = _text(want.get("pool"))
    if drift or (pool and profile.pool and pool != profile.pool):
        return ("ready (drift)", f"the profile on {record.name} was rendered from another version of this entry",
                f"{admin} re-applies edh-on-aws/eks for {record.name}, or update your checkout.")
    return "ready", None, None


def entry_readiness(client, settings, entries: Mapping, *, cluster: str | None = None) -> dict:
    """``{entry_id: {"state", "reason", "fix", <detail>}}`` for catalog entries on the EKS front door.

    ``entries`` maps entry ids to ``{"digest", "marker", "gpus", "pool"}``. At most one EDH GET
    (``list_clusters``), none when the team settings record no cluster. A feature-flag or token-scope refusal and
    any other EDH error propagate (the caller classifies them).
    """
    team = team_settings(settings)
    if not team.configured:
        reason = "your team's settings record no EKS front door (edh.eks)"
        fix = ("The PAI administrator deploys the EKS front door for a cluster (edh-on-aws/eks); then pai edh init "
               "--refresh records it in the team settings.")
        return {eid: {"state": "not-deployed", "reason": reason, "fix": fix} for eid in entries}
    if cluster is not None:
        check_cluster_name(cluster)
    visible = set(visible_clusters(client))
    result = {}
    for eid, want in entries.items():
        want = want if isinstance(want, Mapping) else {}
        offering = [r for r in team.clusters.values() if eid in r.profiles and (cluster is None or r.name == cluster)]
        live = [r for r in offering if r.name in visible]
        if not live:
            named = team.clusters.get(cluster) if cluster is not None else None
            if cluster is not None and cluster not in visible:
                state = {"state": "not-visible", "reason": f"cluster {cluster} is not visible to this EDH cluster",
                         "fix": "The PAI administrator sets the visibility tag on it in the cluster's own root, after "
                                "edh-on-aws/eks."}
            elif cluster is not None and named is None:
                state = {"state": "not-deployed",
                         "reason": f"cluster {cluster} is not one of your team's EKS front doors (edh.eks)",
                         "fix": "The PAI administrator deploys edh-on-aws/eks for it; then pai edh init --refresh."}
            elif named is not None:
                offered = ", ".join(sorted(named.profiles)) or "none"
                state = {"state": "not-deployed", "reason": f"cluster {cluster} offers no profile {eid} (it offers: "
                                                            f"{offered})",
                         "fix": f"The PAI administrator enables {eid} in edh-on-aws/eks for {cluster}; then pai edh "
                                "init --refresh."}
            elif offering:
                names = ", ".join(sorted(r.name for r in offering))
                state = {"state": "not-visible", "reason": f"cluster {names} offers it but is not visible to this EDH "
                                                           "cluster",
                         "fix": "The PAI administrator sets the visibility tag in the cluster's own root, after "
                                "edh-on-aws/eks."}
            else:
                state = {"state": "not-deployed"}
            result[eid] = state
            continue
        ranked = []
        for record in sorted(live, key=lambda r: (r.name != team.default_cluster, r.name)):
            state, reason, fix = _ready_state(record, record.profiles[eid], want)
            ranked.append((state, reason, fix, record))
        ready = [r for r in ranked if r[0].startswith("ready")]
        if ready and ready[0][3].name == team.default_cluster:
            ready = ready[:1]
        state, reason, fix, record = (ready or ranked)[0]
        profile = record.profiles[eid]
        types = record.pool_types(profile.pool)
        result[eid] = {
            "state": state, "reason": reason, "fix": fix,
            "cluster": record.name, "clusters": [r[3].name for r in ready] or [record.name],
            "namespace": record.namespace, "image": profile.image, "instance_type": types[0] if types else None,
            "instance_types": types, "region": record.profile_region(profile) or getattr(settings, "region", None),
            "contract": profile.contract, "outputs_bucket": record.outputs_bucket, "records": record.records,
            "marker": profile.marker, "pool": profile.pool, "gpus": profile.gpus,
            "max_runtime_s": profile.max_runtime_s, "default_runtime_s": profile.default_runtime_s,
            "kubernetes_version": record.kubernetes_version,
        }
    return result


def _env_items(env: Any) -> list:
    items = []
    seen = set()
    for item in env or []:
        if not isinstance(item, Mapping) or set(item) - {"name", "value"}:
            raise BatchFailure(EXIT_USAGE, "environment entries are {name, value} pairs with plain values; references "
                                           "(valueFrom) are not sent")
        name, value = item.get("name"), item.get("value")
        if not isinstance(name, str) or not ENV_NAME_RE.match(name):
            raise BatchFailure(EXIT_USAGE, f"{name!r} is not a valid environment variable name")
        if not isinstance(value, str):
            raise BatchFailure(EXIT_USAGE, f"{name}: environment values are strings")
        problem = secret_problem(name, value)
        if problem:
            raise BatchFailure(EXIT_USAGE, problem)
        if name in seen:
            raise BatchFailure(EXIT_USAGE, f"environment name {name} is given twice")
        seen.add(name)
        items.append({"name": name, "value": value})
    size = len(json.dumps(items, separators=(",", ":")).encode())
    if size > ENV_BUDGET_BYTES:
        raise BatchFailure(EXIT_USAGE, f"the environment is {size} bytes, above the {ENV_BUDGET_BYTES}-byte budget: "
                                       "shorten the longest values")
    return items


def _strings_list(value: Any, what: str) -> list:
    if value is None:
        return []
    if not isinstance(value, (list, tuple)) or not all(isinstance(v, str) for v in value):
        raise BatchFailure(EXIT_USAGE, f"{what} must be a list of strings")
    return list(value)


def _form_number(value: Any, what: str) -> str:
    number = _number(value)
    if number is None or number <= 0:
        raise BatchFailure(EXIT_USAGE, f"{what} must be a positive number")
    return str(number)


def build_job_form(*, cluster, namespace, image, job_name, gpus, cpu, memory_gib, args, env, command=None,
                   instance_type=None) -> dict:
    """EDH's form for ``POST /api/containers/eks/job``. The namespace is always sent (EDH's own default is
    ``default``); ``instance_type`` only when given (it must be one of the profile's pool types); cpu and memory
    only when given (otherwise EDH's defaults, which the front door replaces with the profile's shape); memory in
    GiB (EDH multiplies by 1024 and writes Mi)."""
    cluster = check_cluster_name(cluster)
    namespace = check_namespace(namespace)
    job_name = check_job_name(job_name, "job name")
    image = _text(image)
    if not image or len(image) > 1000 or re.search(r"\s", image):
        raise BatchFailure(EXIT_USAGE, "the job needs the profile's image (a registry URI)")
    count = _int(gpus)
    if count is None or count < 1:
        raise BatchFailure(EXIT_USAGE, "EKS front-door jobs need at least 1 GPU (CPU-only jobs are not offered)")
    form = {"image_uri": image, "eks_cluster": cluster, "namespace": namespace, "job_name": job_name,
            "gpu": str(count)}
    if cpu is not None:
        form["cpu"] = _form_number(cpu, "cpu")
    if memory_gib is not None:
        form["memory"] = _form_number(memory_gib, "memory")
    if instance_type:
        if not INSTANCE_TYPE_RE.match(str(instance_type)):
            raise BatchFailure(EXIT_USAGE, f"{instance_type!r} is not an EC2 instance type")
        form["instance_type"] = str(instance_type)
    form["envVars"] = json.dumps(_env_items(env), separators=(",", ":"))
    arguments = _strings_list(args, "args")
    if arguments:
        form["overrideArgs"] = json.dumps(arguments, separators=(",", ":"))
    words = _strings_list(command, "command")
    if words:
        form["overrideCommands"] = json.dumps(words, separators=(",", ":"))
    return form


def check_form(form: Mapping) -> dict:
    """Refuse a form that is not one this module would build (defence in depth before the POST)."""
    if not isinstance(form, Mapping):
        raise BatchFailure(EXIT_USAGE, "the EKS job request must be a form")
    leaked = NEVER_SENT & set(form)
    if leaked:
        raise BatchFailure(EXIT_USAGE, f"refusing to send {sorted(leaked)}: EDH takes the owner from your token")
    unknown = set(form) - set(FORM_FIELDS)
    if unknown:
        raise BatchFailure(EXIT_USAGE, f"refusing to send unknown fields {sorted(unknown)}")
    clean = {str(k): str(v) for k, v in form.items() if v is not None}
    for required in ("image_uri", "eks_cluster", "namespace", "job_name", "gpu", "envVars"):
        if not clean.get(required):
            raise BatchFailure(EXIT_USAGE, f"the EKS job request lacks {required}")
    check_cluster_name(clean["eks_cluster"])
    check_namespace(clean["namespace"])
    check_job_name(clean["job_name"], "job name")
    try:
        env = json.loads(clean["envVars"])
    except ValueError:
        raise BatchFailure(EXIT_USAGE, "envVars is not valid JSON (EDH would silently drop it)") from None
    _env_items(env)
    for key in ("overrideArgs", "overrideCommands"):
        if key in clean:
            try:
                _strings_list(json.loads(clean[key]), key)
            except ValueError:
                raise BatchFailure(EXIT_USAGE, f"{key} is not valid JSON") from None
    if not re.fullmatch(r"[1-9][0-9]?", clean["gpu"]):
        raise BatchFailure(EXIT_USAGE, "gpu must be a whole number of at least 1")
    return clean


def submit_job(client, settings, form: Mapping) -> dict:
    """Submit once (never retried) and verify. Returns ``{"name", "cluster", "namespace", "uid", "verified",
    "warnings"}``.

    After a lost reply (timeout or transport error) the job is looked up by name in the caller's own listing before
    anyone submits again. Then one listing gets the UID and checks that the front door's policies completed the
    Job (a GPU limit, the job service account, the EDH pool, a deadline); a Job without them is reported with
    exit 5 and a cancel hint. A Job that the listing does not show is "unknown" (``verified`` None), never failed.
    """
    clean = check_form(form)
    name, cluster, namespace = clean["job_name"], clean["eks_cluster"], clean["namespace"]
    gpus = int(clean["gpu"])
    warnings: list = []
    job = None
    try:
        reply = client.request("POST", JOB_PATH, form=clean)
    except Exception as exc:  # noqa: BLE001 - mapped below; a write is never retried
        mapped = failure(exc, cluster=cluster, namespace=namespace, name=name)
        if mapped is None:
            raise
        mapped.stage = "submit"
        if mapped.exit_code not in (EXIT_TIMEOUT, EXIT_TRANSPORT):
            raise mapped from None
        job = _quiet_lookup(client, settings, name, cluster, namespace)
        if job is None:
            mapped.hint = (f"The job may still have been submitted. Check with `pai edh eks list` (job name {name}) "
                           "before submitting again.")
            raise mapped from None
        warnings.append(f"EDH's reply was lost ({mapped.message}); found the submitted job by its name")
    else:
        match = _SUBMITTED.search(reply if isinstance(reply, str) else json.dumps(reply, default=str))
        if match is None:
            warnings.append("EDH's reply did not confirm the submission; checking its listing")
    if job is None:
        job = _quiet_lookup(client, settings, name, cluster, namespace)
    if job is None:
        warnings.append(f"EDH's listing does not show {name} yet, so the front door's job shape is not confirmed (EDH "
                        "also answers an empty listing when it cannot list a cluster); check with `pai edh eks show "
                        f"{name}`")
        return {"name": name, "cluster": cluster, "namespace": namespace, "uid": None, "verified": None,
                "warnings": warnings}
    problems = shape_problems(job, gpus)
    if problems:
        raise BatchFailure(
            EXIT_EDH, f"job {name} was created without the front door's job shape ({'; '.join(problems)})",
            hint=(f"Cancel it now: pai edh eks cancel {name} --cluster {cluster} --yes. Then ask the PAI "
                  f"administrator to check the front door on {cluster} (pai edh doctor --aws)."),
            stage="verify", data={"name": name, "cluster": cluster, "namespace": namespace, "uid": job.get("uid"),
                                  "verified": False, "problems": problems})
    return {"name": name, "cluster": cluster, "namespace": namespace, "uid": job.get("uid"), "verified": True,
            "warnings": warnings}


def list_jobs(client, settings, *, namespace: str | None = None) -> list:
    """The caller's EKS Jobs (``job_view`` projections), newest first. An empty list means "unknown"."""
    return own_jobs(client, settings, namespace=namespace)


def delete_job(client, *, cluster: str, namespace: str, name: str) -> None:
    """``DELETE /api/containers/eks/job`` (form fields); EDH checks the owner again. Error mapping only."""
    try:
        client.request("DELETE", JOB_PATH, form={"eks_cluster": cluster, "job_name": name, "namespace": namespace})
    except Exception as exc:  # noqa: BLE001
        _raise_mapped(exc, cluster=cluster, namespace=namespace, name=name)


def cancel_job(client, settings, *, cluster: str, namespace: str, name: str, job: Mapping | None = None) -> None:
    """Delete one of the caller's Jobs, found first in the caller's own listing (exit 4 when it is not there).

    ``job`` is the caller's listed Job when the caller has just listed it (saves one listing). EDH answers a
    missing or foreign Job with HTTP 500, sometimes without a message, so after a failed delete the listing decides:
    a Job that is no longer the caller's exits 4, any other failure exits 5.
    """
    cluster = check_cluster_name(cluster)
    namespace = check_namespace(namespace)
    name = check_job_name(name, "job name")
    if job is not None and (job.get("name"), job.get("cluster"), job.get("namespace")) != (name, cluster, namespace):
        job = None
    if job is None:
        job = find_job(own_jobs(client, settings, namespace=namespace, cluster_param=cluster), name, cluster)
    if job is None:
        raise BatchFailure(EXIT_NOT_FOUND, f"job {name} is not among your EKS jobs in {namespace} on {cluster}",
                           hint="EDH lists only your own jobs, and removes finished jobs after their retention time "
                                "(one day by default).")
    try:
        delete_job(client, cluster=cluster, namespace=namespace, name=name)
    except BatchFailure as exc:
        if exc.exit_code in (EXIT_AUTH, EXIT_TIMEOUT, EXIT_TRANSPORT):
            raise
        lowered = str(exc.message).lower()
        if "not found" in lowered or "belong" in lowered or _quiet_lookup(client, settings, name, cluster,
                                                                           namespace) is None:
            exc.exit_code = EXIT_NOT_FOUND
            exc.message = f"job {name} on {cluster} is not (or no longer) one of your EKS jobs ({exc.message})"
        raise


EKS_INTERFACE = ("entry_readiness", "build_job_form", "submit_job", "list_jobs", "cancel_job")


# =============================================================================================================
# Token-only checks for `pai edh doctor`
# =============================================================================================================

def doctor_findings(get, settings, *, user: str | None = None, allows=None) -> list:
    """The EKS front door's token-only checks for ``pai edh doctor`` (EDH GETs only, no AWS call).

    ``get(path, params)`` returns ``(message, error)`` (the doctor's cached GET); ``allows(method, path)`` says
    whether the token's scope allows a call (None: try it). Each finding is ``{"key", "status", "message",
    "remediation", "details"}``, status ``pass``, ``warn``, ``fail`` or ``skip``:

    - ``eks.namespace``: every recorded front door uses an EDH job namespace (never default, kube-* or osmo*);
    - ``eks.user-label``: the EDH user name is a valid Kubernetes label value (EDH labels every Job with it);
    - ``eks.access``: EDH's EKS pages answer for this user (feature flag on, token with the EKS paths);
    - ``eks.clusters``: every visible cluster is one of the team's front doors (a visible cluster without one would
      run raw EDH jobs), at most two are visible, and every recorded front door is visible;
    - ``eks.version``: every recorded front door's cluster runs Kubernetes 1.36 or later;
    - ``eks.reach``: one job listing per namespace succeeds, so EDH reaches every visible cluster's API. It does
      not prove the namespace role (EDH answers an empty listing when it cannot list); ``--aws`` checks that.
    """
    team = team_settings(settings)
    findings: list = []

    def add(key, status, message, remediation="", **details):
        findings.append({"key": key, "status": status, "message": message, "remediation": remediation,
                         "details": {k: v for k, v in details.items() if v is not None}})

    setup = ("The PAI administrator deploys the EKS front door for a cluster (edh-on-aws/eks); then pai edh init "
             "--refresh records it in the team settings (edh.eks).")
    problems = sorted(r.problem for r in team.clusters.values() if r.problem)
    if team.configured:
        add("eks.namespace", "fail" if problems else "pass",
            "; ".join(problems) if problems else "Every recorded front door uses an EDH job namespace: "
            + ", ".join(team.namespaces()) + ".",
            "Fix edh.eks in config.json, or run pai edh init --refresh." if problems else "")
    label = user_label_problem(user)
    if label or team.configured:
        if label:
            text = label
            fix = "Ask whoever administers EDH users for a name that starts and ends with a letter or digit."
        elif user:
            text, fix = f"The EDH user name {user} is a valid Kubernetes label value.", ""
        else:
            text, fix = "No EDH user name is known yet.", ""
        add("eks.user-label", "fail" if label else "pass", text, fix)
    if allows is not None and not allows("GET", CLUSTERS_PATH):
        add("eks.access", "warn" if team.configured else "skip", "Your token cannot call EDH's EKS paths.",
            _SCOPE_HINT if team.configured else "")
        return findings
    message, err = get(CLUSTERS_PATH, None)
    if err is not None:
        if isinstance(err, EdhFeatureUnavailable):
            text, fix = "EDH's Amazon EKS pages and API are not enabled for you.", _FEATURE_HINT
        elif isinstance(err, EdhAuthError):
            text, fix = "Your token cannot call EDH's EKS paths.", _SCOPE_HINT
        else:
            text, fix = f"Listing EKS clusters failed: {_scrub(getattr(err, 'message', None) or err)}", \
                "Try again; if it persists, ask the PAI administrator (pai edh doctor --aws)."
        add("eks.access", "fail" if team.configured else "skip", text, fix if team.configured else "")
        return findings
    visible = sorted({str(n) for n in message if isinstance(n, str)}) if isinstance(message, list) else []
    add("eks.access", "pass", "EDH's Amazon EKS pages answer for you.", visible=visible)
    if not visible and not team.configured:
        add("eks.clusters", "skip", "The EKS front door is not set up: no EKS cluster is visible and the team settings "
            "record none.", setup)
        return findings
    if visible and not team.configured:
        # A computer without the team's EKS settings (a new laptop): not an isolation problem, a missing setting.
        add("eks.clusters", "warn", f"EDH shows EKS clusters ({', '.join(visible)}), but your settings name no EKS "
            "front door yet, so runs from here use AWS Batch only.",
            "Run pai edh init --refresh with AWS credentials, or use your team's settings (config.json). Docs: "
            "edh-on-aws/docs/run-on-eks.md#get-the-teams-eks-settings", visible=visible)
        return findings
    unapproved = [n for n in visible if n not in team.clusters]
    hidden = sorted(n for n in team.clusters if n not in visible)
    if unapproved:
        add("eks.clusters", "fail", "EKS clusters are visible to EDH that are not your team's front doors: "
            f"{', '.join(unapproved)}. EDH users can submit jobs there that no front door completes.",
            "The PAI administrator removes their visibility tag (edh:visibility:<cluster_id>), or deploys the front "
            "door for them (edh-on-aws/eks); then pai edh init --refresh.", visible=visible)
    elif len(visible) > 2:
        add("eks.clusters", "warn", f"{len(visible)} EKS clusters are visible: each one that EDH cannot reach fails "
            "every EKS listing.", "The PAI administrator exposes only clusters in use.", visible=visible)
    elif hidden:
        add("eks.clusters", "warn", "The team settings record front doors that EDH does not show: "
            f"{', '.join(hidden)}.",
            "The PAI administrator sets the visibility tag in the cluster's own root after edh-on-aws/eks, or "
            "pai edh init --refresh drops a front door that is gone.", visible=visible)
    elif not visible:
        add("eks.clusters", "warn", "No EKS cluster is visible to EDH, but the team settings record front doors.",
            setup)
    else:
        add("eks.clusters", "pass", "Every visible EKS cluster is one of your team's front doors: "
            + ", ".join(visible) + ".", visible=visible)
    if team.configured:
        old = sorted(f"{r.name} ({r.kubernetes_version})" for r in team.clusters.values() if r.unsupported)
        unknown = sorted(r.name for r in team.clusters.values() if supports_front_door(r.kubernetes_version) is None)
        if old:
            add("eks.version", "fail", "Front doors on clusters below Kubernetes 1.36: " + ", ".join(old) + ".",
                "The PAI administrator upgrades the cluster in its own root, then re-applies edh-on-aws/eks.")
        elif unknown:
            add("eks.version", "warn", "The team settings record no Kubernetes version for: " + ", ".join(unknown)
                + ".", "Run pai edh init --refresh, or pai edh doctor --aws.")
        else:
            add("eks.version", "pass", "Every recorded front door runs Kubernetes 1.36 or later.")
    if team.configured and visible and (allows is None or allows("GET", JOBS_PATH)):
        failed = []
        for ns in team.namespaces():
            _, err = get(JOBS_PATH, {"cluster": team.any_cluster_name() or visible[0], "namespace": ns})
            if err is not None:
                failed.append(f"{ns}: {_scrub(getattr(err, 'message', None) or err)}")
        if failed:
            add("eks.reach", "fail", "EDH's EKS job listing failed (" + "; ".join(failed) + ").",
                "One visible cluster that EDH cannot reach fails every listing: the PAI administrator checks the API "
                "path from EDH's controller (pai edh doctor --aws).")
        else:
            add("eks.reach", "pass", "EDH lists your EKS jobs on every visible cluster (this does not prove the "
                "namespace role; pai edh doctor --aws checks the front door).")
    return findings


# =============================================================================================================
# AWS reads with the caller's own credentials (optional)
# =============================================================================================================

def live_version(settings, cluster: str, region: str | None) -> str | None:
    """The cluster's Kubernetes version from ``eks:DescribeCluster`` with the caller's own credentials, or None
    (no credentials, no permission, no such cluster). Read only."""
    session = aws_session(settings, region)
    if session is None:
        return None
    try:
        reply = session.client("eks", region_name=region).describe_cluster(name=cluster)
    except Exception:  # noqa: BLE001 - optional detail
        return None
    return _text((reply.get("cluster") or {}).get("version")) if isinstance(reply, Mapping) else None


__all__ = [
    "API", "DEFAULT_NAMESPACE", "EKS_INTERFACE", "SERVICE_ACCOUNT", "ClusterRecord", "Profile", "Team",
    "build_job_form", "cancel_job", "check_form", "check_namespace", "default_job_name", "derive_state",
    "doctor_findings",
    "entry_readiness", "failure", "job_view", "list_jobs", "own_jobs", "shape_problems", "submit_job",
    "team_block", "team_record", "team_settings", "visible_clusters",
]
