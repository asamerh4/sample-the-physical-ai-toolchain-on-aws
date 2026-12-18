"""Readiness per backend, and the choice of ``--backend auto``. Pure functions over data the caller fetched.

The run commands fetch at most three EDH listings (``job_definition?status=ACTIVE``, ``job_queue``,
``eks/list_clusters``), plus the team's ``edh.eks`` block and a local probe (container runtime, CDI GPUs, GPU
memory), and pass them here. ``ListingCache`` keeps the listings for 60 s in the state directory, projected to the
fields readiness needs.

States (``Readiness.state``):

=================== =============================================================================================
``ready``           Batch: an ACTIVE definition tagged ``pai:workload=<id>`` and ``pai:protected=true``, by
                    revision, pinned by digest, with a timeout, whose ``PAI_CATALOG`` matches the lock and whose
                    ``pai:queue`` is visible and enabled. EKS: an approved, visible cluster with a profile for the
                    entry. Local: a runtime, enough CDI GPUs and enough GPU memory
``ready (drift)``   deployed from another version of the entry than this checkout's lock
``ready (legacy)``  Batch: deployed without the run contract although the entry wants it
``not-deployed``    no definition, or no profile; ``reason`` says why when the team configuration knows
``not-visible``     the definition exists but its queue is not visible to this EDH cluster
``disabled``        the queue is DISABLED (the kill switch); EKS: the team's GPU quota is 0
``not-allowed``     EDH refused the listing (feature flag, token scope)
``unreachable``     EDH's listing failed
``needs-runtime``   local: no Podman or Docker
``needs-gpu``       local: no GPU visible through CDI, too few, or too little memory
``unknown``         local: not probed
``-``               the entry declares no such backend (or, locally, does not support it yet)
=================== =============================================================================================
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

from pai.edh.catalog.errors import Conflict, NotReady
from pai.edh.catalog.model import Entry, Lock

READY = "ready"
DRIFT = "ready (drift)"
LEGACY = "ready (legacy)"
NOT_DEPLOYED = "not-deployed"
NOT_VISIBLE = "not-visible"
DISABLED = "disabled"
NOT_ALLOWED = "not-allowed"
UNREACHABLE = "unreachable"
NEEDS_RUNTIME = "needs-runtime"
NEEDS_GPU = "needs-gpu"
UNKNOWN = "unknown"
NONE = "-"
READY_STATES = frozenset({READY, DRIFT, LEGACY})
CACHE_SECONDS = 60
DOC_DEPLOY = "edh-on-aws/docs/training-jobs.md#deploy-an-entry"

# Why the deployment skipped an entry (the catalog's skip reasons), as `pai edh init --refresh` records them.
SKIP_REASONS = {
    "off": "it is off by default: the PAI admin adds it to catalog_enabled",
    "needs-image": "its image is not in the image lock: the PAI admin runs pai edh admin catalog images "
                   "--build --write-lock, then applies",
    "needs-change": "its image lacks a feature it needs: the PAI maintainers rebuild the image",
    "needs-contract": "it needs the run contract and the locked image has none: the PAI admin runs pai edh admin "
                      "catalog images --build --write-lock, then applies",
    "no-component": "its compute environment is not deployed: the PAI admin applies the component with "
                    "enable_batch = true, then edh-on-aws/infra",
    "does-not-fit": "it does not fit the component's instance type: the PAI admin chooses a larger instance type",
    "needs-adoption-value": "an adoption value is missing: the PAI admin sets catalog_adoption_values, then applies",
    "no-pool": "the EKS pool it names is not defined: the PAI admin adds it to gpu_pools in edh-on-aws/eks",
}


class Unavailable:
    """A listing EDH did not answer: ``state`` is ``not-allowed`` (feature flag or token scope) or ``unreachable``."""

    def __init__(self, state: str, reason: str = ""):
        if state not in (NOT_ALLOWED, UNREACHABLE):
            raise ValueError(state)
        self.state = state
        self.reason = reason

    def __repr__(self) -> str:
        return f"Unavailable({self.state!r})"


@dataclass(frozen=True)
class LocalProbe:
    """What this machine offers: a container runtime, CDI GPU devices and the smallest GPU's memory."""

    runtime: str | None = None
    gpus: int = 0
    gpu_memory_gib: int | None = None


@dataclass(frozen=True)
class Readiness:
    backend: str
    state: str
    detail: str = ""
    reason: str | None = None       # a skip reason or a cause key (needs-image, queue-disabled, ...)
    fix: str | None = None          # who does what
    data: dict = field(default_factory=dict)

    @property
    def ready(self) -> bool:
        return self.state in READY_STATES

    def as_dict(self) -> dict:
        return {"backend": self.backend, "state": self.state, "detail": self.detail or None, "reason": self.reason,
                "fix": self.fix, **({"data": self.data} if self.data else {})}


# ------------------------------------------------------------------------------------------------ projections

def _tags(item: dict) -> dict:
    tags = item.get("tags")
    return tags if isinstance(tags, dict) else {}


def _env(definition: dict) -> dict:
    container = definition.get("containerProperties") or {}
    return {e.get("name"): e.get("value") for e in container.get("environment") or [] if isinstance(e, dict)}


def project_definition(definition: dict) -> dict:
    """The fields of an EDH definition listing item that readiness uses (never other environment values)."""
    env = _env(definition)
    tags = _tags(definition)
    container = definition.get("containerProperties") or {}
    return {
        "name": definition.get("jobDefinitionName"),
        "arn": definition.get("jobDefinitionArn"),
        "revision": definition.get("revision"),
        "status": definition.get("status"),
        "type": definition.get("type"),
        "image": container.get("image"),
        "timeout": (definition.get("timeout") or {}).get("attemptDurationSeconds"),
        "workload": tags.get("pai:workload"),
        "protected": tags.get("pai:protected"),
        "queue": tags.get("pai:queue"),
        "instance_type": tags.get("pai:instance-type"),
        "catalog": env.get("PAI_CATALOG"),
        "contract": "v1" if env.get("PAI_RUN_CONTRACT") else "none",
    }


def project_queue(queue: dict) -> dict:
    return {"name": queue.get("jobQueueName"), "arn": queue.get("jobQueueArn"), "state": queue.get("state"),
            "status": queue.get("status")}


def _projected(items, project) -> list:
    out = []
    for item in items or []:
        if isinstance(item, dict):
            out.append(item if "jobDefinitionName" not in item and "jobQueueName" not in item else project(item))
    return out


def _cluster_names(clusters) -> list:
    out = []
    for item in clusters or []:
        if isinstance(item, str):
            out.append(item)
        elif isinstance(item, dict):
            name = item.get("name") or item.get("cluster_name") or item.get("clusterName")
            if name:
                out.append(str(name))
    return out


# --------------------------------------------------------------------------------------------------- per backend

def _fix(entry: Entry, backend: str, reason: str | None) -> str:
    if reason in SKIP_REASONS:
        return f"{entry.id} is not deployed on {backend}: {SKIP_REASONS[reason]}. Docs: {DOC_DEPLOY}"
    if backend == "batch":
        return (f"{entry.id} has no visible definition. The PAI admin deploys it: add it to catalog_enabled (if it is off "
                "by default), lock its image (pai edh admin catalog images --build --write-lock), then terraform "
                f"-chdir=edh-on-aws/infra apply. Docs: {DOC_DEPLOY}")
    return (f"{entry.id} has no EKS profile on a visible cluster: the PAI admin enables it and re-applies edh-on-aws/eks "
            "for that cluster; then pai edh init --refresh")


def batch_readiness(entry: Entry, definitions, queues, skipped: Mapping | None = None) -> Readiness:
    if not entry.declares("batch"):
        return Readiness("batch", NONE, "the entry has no Batch backend")
    if isinstance(definitions, Unavailable):
        return Readiness("batch", definitions.state, definitions.reason or "EDH did not list the job definitions",
                         definitions.state,
                         "your EDH token or EDH's feature flags do not allow AWS Batch: run pai edh login, or see "
                         "pai edh doctor" if definitions.state == NOT_ALLOWED else "retry later; pai edh doctor checks EDH")
    if definitions is None:
        return Readiness("batch", UNKNOWN, "not checked")
    mine = [d for d in _projected(definitions, project_definition)
            if d.get("workload") == entry.id and str(d.get("protected")) == "true"
            and (d.get("status") in (None, "ACTIVE"))]
    if not mine:
        reason = ((skipped or {}).get(entry.id) or {}).get("batch")
        detail = SKIP_REASONS.get(reason, "no visible definition") if reason else "no visible definition"
        return Readiness("batch", NOT_DEPLOYED, detail, reason, _fix(entry, "batch", reason))
    best = max(mine, key=lambda d: int(d.get("revision") or 0))
    problems = []
    arn = best.get("arn") or ""
    if not arn.rsplit(":", 1)[-1].isdigit():
        problems.append("the definition has no revision ARN")
    if "@sha256:" not in str(best.get("image") or ""):
        problems.append("its image is not pinned by digest")
    if not best.get("timeout"):
        problems.append("it has no timeout")
    if best.get("type") not in (None, "container"):
        problems.append("it is not a container definition")
    data = {"definition": best.get("name"), "revision": best.get("revision"), "arn": arn or None,
            "queue": best.get("queue"), "instance_type": best.get("instance_type"), "image": best.get("image"),
            "contract": best.get("contract"), "deployed": best.get("catalog")}
    if problems:
        return Readiness("batch", NOT_DEPLOYED, "; ".join(problems), "malformed",
                         "the definition was not deployed by edh-on-aws/infra: the PAI admin re-applies it", data)
    if entry.requires_contract and best.get("contract") != "v1":
        return Readiness("batch", NOT_DEPLOYED, SKIP_REASONS["needs-contract"], "needs-contract",
                         f"{entry.id} needs the run contract on Batch, and the deployed image has none: the PAI admin "
                         "runs pai edh admin catalog images --build --write-lock, then applies.", data)
    queue_name = best.get("queue")
    if isinstance(queues, Unavailable):
        return Readiness("batch", queues.state, queues.reason or "EDH did not list the job queues", queues.state,
                         "run pai edh login, or see pai edh doctor" if queues.state == NOT_ALLOWED
                         else "retry later; pai edh doctor checks EDH", data)
    queue = next((q for q in _projected(queues, project_queue) if q.get("name") == queue_name), None)
    if queue is None:
        return Readiness("batch", NOT_VISIBLE, f"its queue {queue_name or '(none)'} is not visible to this EDH cluster",
                         "queue-not-visible", "the PAI admin re-applies edh-on-aws/infra (the queue needs the EDH "
                                              "visibility tag)", data)
    if queue.get("state") == "DISABLED":
        return Readiness("batch", DISABLED, f"queue {queue_name} is DISABLED", "queue-disabled",
                         "the PAI admin switched the queue off; ask them when it comes back", data)
    if queue.get("status") not in (None, "VALID"):
        return Readiness("batch", NOT_VISIBLE, f"queue {queue_name} is {queue.get('status')}", "queue-invalid",
                         "the PAI admin checks the queue (pai edh admin catalog plan)", data)
    detail = f"{best.get('name')}:{best.get('revision')} on {queue_name}"
    if entry.contract == "v1" and best.get("contract") != "v1":
        return Readiness("batch", LEGACY, detail, "legacy",
                         f"the deployed {entry.id} image has no run contract: outputs are kept for CLI runs only, and logs "
                         "need AWS credentials. The PAI admin layers it: pai edh admin catalog images --build "
                         f"{entry.id} --write-lock, then applies.", {**data, "drift": best.get("catalog") != entry.marker})
    if best.get("catalog") != entry.marker:
        return Readiness("batch", DRIFT, detail, "drift",
                         f"deployed {entry.id} is {best.get('catalog') or 'unmarked'}, your checkout is {entry.marker}: "
                         "the PAI admin applies edh-on-aws/infra, or your checkout is older", data)
    return Readiness("batch", READY, detail, None, None, data)


def _profiles(cluster_config: Mapping) -> dict:
    profiles = cluster_config.get("profiles") or {}
    if isinstance(profiles, list):
        return {str(p): {} for p in profiles}
    return {str(k): (v if isinstance(v, Mapping) else {}) for k, v in profiles.items()} if isinstance(profiles, Mapping) \
        else {}


def _digest_matches(profile: Mapping, entry: Entry) -> bool | None:
    deployed = profile.get("catalog_digest") or profile.get("catalogDigest")
    if not deployed:
        return None
    text = str(deployed)
    if text.startswith("v1/"):
        return text == entry.marker
    text = text[len("sha256:"):] if text.startswith("sha256:") else text
    full = entry.digest[len("sha256:"):]
    return full.startswith(text) if len(text) >= 12 else False


def eks_readiness(entry: Entry, clusters, eks_config: Mapping | None, cluster: str | None = None) -> Readiness:
    if not entry.declares("eks"):
        return Readiness("eks", NONE, "the entry has no EKS backend")
    if isinstance(clusters, Unavailable):
        return Readiness("eks", clusters.state, clusters.reason or "EDH did not list the EKS clusters", clusters.state,
                         "your EDH token predates the EKS paths, or EDH's flags deny them: run pai edh login"
                         if clusters.state == NOT_ALLOWED else "one unreachable cluster fails EDH's listing; retry later")
    configured = (eks_config or {}).get("clusters") or {}
    if not isinstance(configured, Mapping) or not configured:
        return Readiness("eks", NOT_DEPLOYED, "this team has no EKS front door configured", "no-eks",
                         "the PAI admin deploys the EKS front door (edh-on-aws/eks); then pai edh init --refresh")
    if clusters is None:
        visible = list(configured)
        checked = False
    else:
        visible = [name for name in _cluster_names(clusters) if name in configured]
        checked = True
    if cluster:
        visible = [name for name in visible if name == cluster]
        if not visible:
            return Readiness("eks", NOT_DEPLOYED, f"cluster {cluster} is not visible or not approved for this team",
                             "no-cluster", "choose a cluster from pai edh eks clusters")
    offering, drifted, quota_off = [], [], []
    for name in visible:
        config = configured[name] if isinstance(configured[name], Mapping) else {}
        profile = _profiles(config).get(entry.id)
        if profile is None:
            continue
        quota = config.get("quota_gpus", config.get("quotaGpus"))
        if quota is not None and str(quota) == "0":
            quota_off.append(name)
            continue
        offering.append(name)
        if _digest_matches(profile, entry) is False:
            drifted.append(name)
    data = {"clusters": offering, "checked": checked}
    if offering:
        if len(drifted) == len(offering):
            return Readiness("eks", DRIFT, ", ".join(offering), "drift",
                             "the EKS profile was deployed from another version of this entry: the PAI admin re-applies "
                             "edh-on-aws/eks, then pai edh init --refresh", data)
        return Readiness("eks", READY, ", ".join(c for c in offering if c not in drifted), None, None,
                         {**data, "clusters": [c for c in offering if c not in drifted]})
    if quota_off:
        return Readiness("eks", DISABLED, f"the GPU quota is 0 on {', '.join(quota_off)}", "quota-zero",
                         "the PAI admin raises the namespace quota in edh-on-aws/eks")
    if not visible:
        return Readiness("eks", NOT_DEPLOYED, "no configured cluster is visible to this EDH cluster", "not-visible",
                         "the PAI admin tags the cluster for EDH (one-time setup for EKS)")
    return Readiness("eks", NOT_DEPLOYED, f"no profile for {entry.id} on {', '.join(visible)}", "no-profile",
                     _fix(entry, "eks", None), {"clusters": visible})


def local_readiness(entry: Entry, probe: LocalProbe | None, gpus: int | None = None) -> Readiness:
    spec = entry.backend("local")
    if spec is None:
        return Readiness("local", NONE, "the entry has no local backend")
    if not spec.get("supported"):
        return Readiness("local", NONE, "this entry cannot run on this machine yet", "unsupported",
                         entry.maturity_note or "see the entry's maturity note: pai edh catalog show " + entry.id)
    if probe is None:
        return Readiness("local", UNKNOWN, "not checked")
    if not probe.runtime:
        return Readiness("local", NEEDS_RUNTIME, "no Podman or Docker on this machine", "no-runtime",
                         "install rootless Podman and the NVIDIA Container Toolkit: see edh-on-aws/containers/README.md")
    need = entry.gpus if gpus is None else int(gpus)
    if probe.gpus < max(need, 1 if need else 0):
        return Readiness("local", NEEDS_GPU, f"{probe.gpus} GPU(s) visible through CDI, {need} needed", "no-gpu",
                         "no NVIDIA GPU visible through CDI: run pai edh container check")
    minimum = spec.get("min_gpu_memory_gib")
    if minimum and probe.gpu_memory_gib is not None and probe.gpu_memory_gib < minimum:
        return Readiness("local", NEEDS_GPU, f"{probe.gpu_memory_gib} GiB of GPU memory, {minimum} GiB needed",
                         "gpu-too-small", f"{entry.id} needs at least {minimum} GiB of GPU memory; this machine has "
                                          f"{probe.gpu_memory_gib} GiB.")
    return Readiness("local", READY, f"{probe.runtime}, {probe.gpus} GPU(s)", None, None,
                     {"runtime": probe.runtime, "gpus": probe.gpus})


def entry_readiness(entry: Entry, *, definitions=None, queues=None, clusters=None, eks_config=None,
                    local: LocalProbe | None = None, skipped: Mapping | None = None, cluster: str | None = None,
                    gpus: int | None = None) -> dict:
    return {"batch": batch_readiness(entry, definitions, queues, skipped),
            "eks": eks_readiness(entry, clusters, eks_config, cluster),
            "local": local_readiness(entry, local, gpus)}


def readiness_matrix(lock: Lock, **listings) -> dict:
    """``{entry id: {"batch": Readiness, "eks": Readiness, "local": Readiness}}`` for every entry of the lock."""
    return {eid: entry_readiness(entry, **listings) for eid, entry in lock.entries.items()}


# ---------------------------------------------------------------------------------------------------- choice

@dataclass(frozen=True)
class Choice:
    backend: str
    readiness: Readiness
    line: str


def _short(state: Readiness) -> str:
    return state.state.replace("-", " ") if state.state != NONE else "none"


def choose_backend(entry: Entry, states: Mapping, requested: str = "auto", *, force_batch: bool = False,
                   require_current: bool = False, lock: Lock | None = None,
                   all_states: Mapping | None = None) -> Choice:
    """The backend to run on. An explicit backend that is not ready exits 4 with its fix; ``auto`` takes the first
    ready backend of ``backends.preferred`` (``force_batch`` when an input waits on an unfinished Batch run).
    ``require_current`` turns drift into exit 8. ``all_states`` (readiness of every entry) adds a did-you-mean."""
    requested = requested or "auto"
    if requested not in ("auto", "batch", "eks", "local"):
        raise NotReady(f"unknown backend {requested!r}: auto, batch, eks or local", exit_code=2)
    if requested != "auto":
        chosen = states.get(requested)
        if chosen is None or not chosen.ready:
            raise NotReady(f"{entry.id} is not ready on {requested}: {chosen.detail if chosen else 'unknown'}",
                           hint=chosen.fix if chosen else None, kind="not-ready")
        if force_batch and requested != "batch":
            raise NotReady(f"an input waits on an unfinished AWS Batch run, so {entry.id} must run on Batch: wait for it, "
                           "or use a pipeline", exit_code=2)
        return _chosen(entry, requested, chosen, states, require_current)
    order = ["batch"] if force_batch else entry.preferred
    for backend in order:
        state = states.get(backend)
        if state is not None and state.ready:
            return _chosen(entry, backend, state, states, require_current)
    parts = [f"{b}: {states[b].detail or _short(states[b])}" for b in ("batch", "eks") if b in states
             and states[b].state != NONE]
    hints = [states[b].fix for b in order if b in states and states[b].fix]
    local = states.get("local")
    if local is not None and local.ready:
        hints.append("run it now on this machine: --local")
    if all_states and lock is not None:
        for other_id, other in all_states.items():
            other_entry = lock.entries.get(other_id)
            if other_id != entry.id and other_entry is not None and other_entry.category == entry.category:
                ready_on = [b for b in ("batch", "eks") if other.get(b) is not None and other[b].ready]
                if ready_on:
                    hints.append(f"did you mean {other_id} (ready on {ready_on[0]})?")
                    break
    raise NotReady(f"{entry.id} is not ready on any backend ({'; '.join(parts) or 'no backend declared'})",
                   hint="\n".join(hints) or None)


def _chosen(entry: Entry, backend: str, state: Readiness, states: Mapping, require_current: bool) -> Choice:
    if state.state == DRIFT and require_current:
        raise Conflict(f"deployed {entry.id} is {state.data.get('deployed') or 'another version'}, your checkout is "
                       f"{entry.marker}: the PAI admin applies edh-on-aws/infra, or drop --require-current.")
    others = [f"{b}: {_short(s)}" for b, s in states.items() if b != backend and b != "local" and s.state != NONE]
    detail = state.detail or state.state
    line = f"backend {backend}: {detail}" + (f" ({', '.join(others)})" if others else "")
    return Choice(backend, state, line)


# ------------------------------------------------------------------------------------------------------ cache

class ListingCache:
    """The EDH listings readiness needs, projected and kept for 60 s in ``<state dir>/catalog-listings.json``
    (owner-only). Only names, tags, revisions, states and the two catalog markers are stored."""

    def __init__(self, state_dir: Path | str, ttl: int = CACHE_SECONDS, clock=time.time):
        self.path = Path(state_dir) / "catalog-listings.json"
        self.ttl = ttl
        self.clock = clock

    def _read(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def get(self, key: str, scope: str):
        """The cached listing for ``key`` (``definitions``, ``queues``, ``clusters``) of ``scope`` (the cluster and
        user it was fetched for), or None when absent or older than the TTL."""
        item = self._read().get(key)
        if not isinstance(item, dict) or item.get("scope") != scope:
            return None
        if self.clock() - float(item.get("at", 0)) > self.ttl:
            return None
        return item.get("items")

    def put(self, key: str, scope: str, items) -> None:
        if key == "definitions":
            items = [project_definition(d) if "jobDefinitionName" in d else d for d in items if isinstance(d, dict)]
        elif key == "queues":
            items = [project_queue(q) if "jobQueueName" in q else q for q in items if isinstance(q, dict)]
        elif key == "clusters":
            items = _cluster_names(items)
        data = self._read()
        data[key] = {"scope": scope, "at": self.clock(), "items": items}
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temp = self.path.with_suffix(".tmp")
        try:
            os.unlink(temp)  # a leftover from an interrupted write
        except FileNotFoundError:
            pass
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)  # never follows a planted file or link
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        os.replace(temp, self.path)

    def fetch(self, key: str, scope: str, loader):
        """The cached listing, else ``loader()`` (stored on success). An ``Unavailable`` answer is not cached."""
        cached = self.get(key, scope)
        if cached is not None:
            return cached
        items = loader()
        if not isinstance(items, Unavailable) and items is not None:
            self.put(key, scope, items)
            return self.get(key, scope) if self.get(key, scope) is not None else items
        return items
