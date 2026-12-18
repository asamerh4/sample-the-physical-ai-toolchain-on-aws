"""``pai edh eks``: GPU jobs on PAI's EKS clusters through EDH ("Amazon EKS Containers").

Commands: ``clusters``, ``submit``, ``list``, ``show``, ``logs``, ``cancel``, ``images``.

Every call goes to EDH's ``/api/containers/eks/*`` and ``/api/containers/ecr/repository`` endpoints with the user's
scoped EDH token (``pai.edh.eks_backend``), so no AWS credentials are needed to submit, list or cancel. EDH creates
each Job with its own controller identity, records the signed-in user as its owner (label ``edh_JobOwner``) and
lists and deletes only that user's Jobs; this module never sends an owner field. AWS is used only for optional reads
with the caller's own credentials: the price estimate (AWS Price List API), the job logs (CloudWatch Logs, when the
cluster's front door ships them) and the Kubernetes version of a cluster the team settings do not describe.

A PAI cluster takes EDH's Jobs only through the PAI EKS front door (``edh-on-aws/eks``, Kubernetes 1.36 or later),
whose admission policies give each Job the shape of one of the cluster's job profiles (image, GPUs, pool, service
account, deadline, outputs) and refuse anything else. What each cluster offers comes from the team's settings
(``edh.eks``, written by ``pai edh init`` from the front door's metadata); a visible cluster without them is not
approved for the team, and nothing is submitted to it.

Rules applied before anything is submitted (``submit``):

- the cluster is visible to this EDH cluster, approved in the team settings, at Kubernetes 1.36 or later, its front
  door is ready and not switched off;
- the namespace is the front door's (never ``default``, ``kube-*`` or ``osmo*``) and is always sent;
- the image is the profile's (pinned by digest), the GPU count is the profile's, cpu and memory stay within the
  profile's bounds, an instance type only from the profile's node pool;
- the job name has 1 to 51 lowercase letters, digits and '-'; the EDH user name is a valid Kubernetes label value;
- environment names are the profile's settings, never secret-like names or values (EDH logs every value); a
  command or arguments only for profiles that allow them;
- the run time is at most the profile's limit (``PAI_EDH_TIMEOUT_SECONDS``).

After the submit one listing gets the job's UID and checks that the front door's policies completed the Job (a
GPU limit, the job service account, the EDH node pool, a deadline); a Job without them exits 5 with a cancel hint.

``pai edh run <entry>`` is the everyday way to run catalog entries (it picks Batch or EKS); these commands stay as
the low-level way.

Exit codes are those of ``pai.edh.output``: 0 ok, 1 aborted, 2 usage, 3 auth (also a token without the EKS paths
and EDH's feature flag), 4 not found or not ready, 5 EDH or front-door refusal, 6 timeout, 7 transport,
8 conflict, plus 10 (``run-failed``: ``logs --follow`` of a job that failed) and 130 (``interrupted``: Ctrl-C in
``list --watch`` or ``logs --follow``; nothing is cancelled).
"""

from __future__ import annotations

import json
import re
import shlex
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

import click

from pai.edh import cmd_batch as batch
from pai.edh import eks_backend as eks
from pai.edh import pricing

BatchFailure = batch.BatchFailure
EXIT_OK = batch.EXIT_OK
EXIT_ABORTED = batch.EXIT_ABORTED
EXIT_USAGE = batch.EXIT_USAGE
EXIT_AUTH = batch.EXIT_AUTH
EXIT_NOT_FOUND = batch.EXIT_NOT_FOUND
EXIT_EDH = batch.EXIT_EDH
EXIT_TRANSPORT = batch.EXIT_TRANSPORT
EXIT_RUN_FAILED = batch.EXIT_RUN_FAILED
EXIT_INTERRUPTED = batch.EXIT_INTERRUPTED

_API = eks.API
# Endpoints these commands call with the user's EDH token (merged into the doctor's scope check; the user scope
# document allows exactly these EKS and ECR paths).
REQUIRED_SCOPES = {
    "eks clusters": [("GET", f"{_API}/list_clusters")],
    "eks submit": [("GET", f"{_API}/list_clusters"), ("POST", f"{_API}/job"), ("GET", f"{_API}/jobs")],
    "eks list / show / logs": [("GET", f"{_API}/list_clusters"), ("GET", f"{_API}/jobs")],
    "eks cancel": [("GET", f"{_API}/list_clusters"), ("GET", f"{_API}/jobs"), ("DELETE", f"{_API}/job")],
    "eks images": [("GET", eks.ECR_PATH)],
}

MIN_WATCH_SECONDS = 60       # every EDH listing asks each visible cluster
LOG_POLL_SECONDS = 5
MAX_LOG_PAGES = 50           # a bounded scan of the log group per poll
MAX_LOG_EVENTS = 10000
VISIBLE_WARNING = 2          # more visible clusters: each one that EDH cannot reach fails every listing

NO_CLUSTER_HINT = ("The PAI administrator exposes a PAI cluster through the EKS front door (edh-on-aws/eks, "
                   "Kubernetes 1.36 or later), which sets the cluster's visibility tag for EDH last. Until then, "
                   "AWS Batch jobs work: pai edh batch definitions.")
NOT_APPROVED_HINT = ("Your team's settings (edh.eks) record each PAI EKS front door; `pai edh init --refresh` with AWS "
                     "credentials writes them from the front door's metadata. A cluster without a front door does not "
                     "run EDH's GPU jobs.")
UPGRADE_HINT = ("The PAI administrator upgrades the cluster to Kubernetes 1.36 or later in the cluster's own root, "
                "applies edh-on-aws/eks for it, and then the team runs pai edh init --refresh.")

_json_option = click.option("--json", "as_json", is_flag=True, help="Print one pai.edh/v1 JSON document.")


# =============================================================================================================
# Patch points (tests replace these)
# =============================================================================================================

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


def _monotonic() -> float:
    return time.monotonic()


def price_quote(instance_type: str, region: str | None, settings, client, reasons: list | None = None):
    """The hourly On-Demand price: the AWS Price List API with the caller's credentials, else EDH's pricing
    endpoint with the token; None when neither answers."""
    return pricing.quote(instance_type, region, settings, client=client, reasons=reasons)


# =============================================================================================================
# Running a command
# =============================================================================================================

def _run(ctx: click.Context, command: str, as_json: bool, body) -> None:
    """``pai.edh.cmd_batch._run`` with the EKS error mapping (hints name the EKS feature and paths)."""
    out = batch._Out(command, batch._json_mode(ctx, as_json))
    client = None
    code = EXIT_OK
    try:
        settings, client = batch._session(ctx)
        data, human = body(out, settings, client)
        batch._store_warnings(client, out)
        out.emit(data, human)
    except click.exceptions.Exit:
        raise
    except (click.Abort, KeyboardInterrupt):
        out.fail(BatchFailure(EXIT_ABORTED, "aborted; nothing more was sent"))
        code = EXIT_ABORTED
    except Exception as exc:  # noqa: BLE001 - known failures become exit codes; anything else propagates
        failure = eks.failure(exc)
        if failure is None:
            raise
        batch._store_warnings(client, out)
        out.fail(failure)
        code = failure.exit_code
    ctx.exit(code)


def _user(settings, client) -> str | None:
    return batch._user(settings, client)


def _human(seconds) -> str:
    return batch._human_duration(seconds) if seconds is not None else ""


def _session_for(settings, region: str | None, cache: dict):
    """One AWS session per command and Region (None without the caller's own credentials)."""
    if region not in cache:
        cache[region] = eks.aws_session(settings, region) if region else None
    return cache[region]


# =============================================================================================================
# Clusters
# =============================================================================================================

def _not_approved_reason(version: str | None) -> str:
    reason = "your team's settings (edh.eks) record no PAI EKS front door for it; nothing is submitted to it"
    if eks.supports_front_door(version) is False:
        reason += (f". It runs Kubernetes {version}, and the EKS front door needs 1.36 or later, so EDH's GPU jobs "
                   "cannot run there")
    return reason


def cluster_rows(settings, team: eks.Team, visible: list, sessions: dict | None = None) -> list:
    """One row per visible or recorded cluster: what EDH shows and what the team settings record."""
    sessions = {} if sessions is None else sessions
    rows = []
    for name in sorted(set(visible) | set(team.clusters)):
        record = team.clusters.get(name)
        version, source = (record.kubernetes_version, "team settings") if record and record.kubernetes_version \
            else (None, None)
        if version is None and name in visible:
            region = getattr(settings, "region", None) or (record.region if record else None)
            if _session_for(settings, region, sessions) is not None:
                version = eks.live_version(settings, name, region)
                source = "aws" if version else None
        row = {"name": name, "visible": name in visible, "approved": record is not None,
               "default": name == team.default_cluster, "namespace": record.namespace if record else None,
               "kubernetes_version": version, "version_source": source,
               "profiles": sorted(record.profiles) if record else [],
               "pools": dict(record.pools) if record else {},
               "max_gpus_per_job": max((g for g in (record.gpus_per_node(p) for p in record.pools) if g),
                                       default=None) if record else None,
               "quota_gpus": record.quota_gpus if record else None,
               "log_group": record.log_group if record else None}
        if record is None:
            row["status"], row["reason"] = "not-approved", _not_approved_reason(version)
        elif record.problem:
            row["status"], row["reason"] = "misconfigured", record.problem
        elif name not in visible:
            row["status"], row["reason"] = ("not-visible", "your team's settings record a front door, but EDH does "
                                                           "not show the cluster (its visibility tag is off, or it is "
                                                           "gone)")
        elif eks.supports_front_door(version) is False:
            row["status"], row["reason"] = ("unsupported", f"it runs Kubernetes {version}; the EKS front door needs "
                                                           "1.36 or later")
        elif record.ready is False:
            row["status"], row["reason"] = "not-ready", "its front door is not ready"
        elif record.disabled:
            row["status"], row["reason"] = "disabled", "its front door is switched off (GPU quota 0)"
        elif not record.profiles:
            row["status"], row["reason"] = "no-profiles", "its front door offers no job profile"
        else:
            row["status"], row["reason"] = "ready", None
        rows.append(row)
    return rows


def _clusters_table(rows: list) -> None:
    batch._table([dict(r, profiles=", ".join(r["profiles"]) or "-", namespace=r["namespace"] or "-",
                       kubernetes_version=r["kubernetes_version"] or "?",
                       name=r["name"] + (" (default)" if r["default"] else ""),
                       gpus=r["max_gpus_per_job"] if r["max_gpus_per_job"] is not None else "-")
                  for r in rows],
                 [("name", "CLUSTER"), ("status", "STATUS"), ("namespace", "NAMESPACE"),
                  ("kubernetes_version", "KUBERNETES"), ("gpus", "GPUS/NODE"), ("profiles", "PROFILES")])


# =============================================================================================================
# Submit: resolution and checks
# =============================================================================================================

def resolve_cluster(team: eks.Team, visible: list, wanted: str | None, settings, sessions: dict) -> eks.ClusterRecord:
    """The cluster to submit to: visible, approved, supported, ready and switched on; fails closed (exit 4)."""
    if not visible:
        raise BatchFailure(EXIT_NOT_FOUND, "no EKS cluster is visible to this EDH cluster", hint=NO_CLUSTER_HINT)
    if wanted:
        eks.check_cluster_name(wanted)
        if wanted not in visible:
            raise BatchFailure(EXIT_NOT_FOUND, f"cluster {wanted} is not visible to this EDH cluster (visible: "
                                               f"{', '.join(visible)})", hint="List them: pai edh eks clusters")
        record = team.clusters.get(wanted)
    else:
        approved = [team.clusters[n] for n in visible if n in team.clusters]
        if team.default_cluster in visible:
            record = team.clusters[team.default_cluster]
        elif len(approved) == 1:
            record = approved[0]
        elif not approved:
            record = None
            wanted = visible[0] if len(visible) == 1 else None
            if wanted is None:
                raise BatchFailure(EXIT_NOT_FOUND, f"none of the visible EKS clusters ({', '.join(visible)}) is one of "
                                                   "your team's EKS front doors", hint=NOT_APPROVED_HINT)
        else:
            names = ", ".join(r.name for r in approved)
            raise BatchFailure(EXIT_USAGE, f"several EKS front doors are visible ({names}): pass --cluster",
                               hint="Or set edh.eks.defaultCluster in config.json.")
    if record is None:
        region = getattr(settings, "region", None)
        version = eks.live_version(settings, wanted, region) if _session_for(settings, region, sessions) else None
        if eks.supports_front_door(version) is False:
            raise BatchFailure(EXIT_NOT_FOUND, f"cluster {wanted} runs Kubernetes {version}: EDH's GPU jobs need the "
                                               "PAI EKS front door, whose admission policies need Kubernetes 1.36 or "
                                               "later", hint=UPGRADE_HINT)
        raise BatchFailure(EXIT_NOT_FOUND, f"cluster {wanted} is not one of your team's EKS front doors: "
                                           f"{_not_approved_reason(version)}", hint=NOT_APPROVED_HINT)
    if record.problem:
        raise BatchFailure(EXIT_USAGE, record.problem,
                           hint="Fix edh.eks in config.json, or run pai edh init --refresh.")
    version = record.kubernetes_version
    if version is None:  # a record without the version: read it with the caller's own credentials, when there are
        region = record.region or getattr(settings, "region", None)
        version = eks.live_version(settings, record.name, region) if _session_for(settings, region, sessions) else None
    if eks.supports_front_door(version) is False:
        raise BatchFailure(EXIT_NOT_FOUND, f"cluster {record.name} runs Kubernetes {version}: the EKS front door's "
                                           "admission policies need Kubernetes 1.36 or later", hint=UPGRADE_HINT)
    if record.ready is False:
        raise BatchFailure(EXIT_NOT_FOUND, f"the EKS front door of cluster {record.name} is not ready",
                           hint="The PAI administrator applies edh-on-aws/eks for it; then pai edh init --refresh.")
    if record.disabled:
        raise BatchFailure(EXIT_NOT_FOUND, f"the EKS front door of cluster {record.name} is switched off (GPU quota 0)",
                           hint="The PAI administrator raises the quota in edh-on-aws/eks when jobs may run again.")
    return record


def resolve_profile(record: eks.ClusterRecord, entry: str | None, image: str | None) -> eks.Profile:
    offered = ", ".join(sorted(record.profiles)) or "none"
    if entry:
        profile = record.profiles.get(entry)
        if profile is None:
            raise BatchFailure(EXIT_NOT_FOUND, f"cluster {record.name} offers no job profile {entry} (it offers: "
                                               f"{offered})",
                               hint="The PAI administrator adds profiles in edh-on-aws/eks; then pai edh init "
                                    "--refresh.")
        if image and not profile.matches_image(image):
            runs = eks.image_path(profile.tag_uri or profile.image)
            raise BatchFailure(EXIT_USAGE, f"job profile {entry} runs only {runs}; drop --image")
    elif image:
        found = [p for p in record.profiles.values() if p.matches_image(image)]
        if not found:
            raise BatchFailure(EXIT_NOT_FOUND, f"no job profile of cluster {record.name} runs {eks.image_path(image)} "
                                               f"(profiles: {offered})",
                               hint="The front door runs the images of its job profiles only: pai edh eks images.")
        if len(found) > 1:
            raise BatchFailure(EXIT_USAGE, f"{eks.image_path(image)} serves several job profiles "
                                           f"({', '.join(sorted(p.id for p in found))}): pass --entry")
        profile = found[0]
    elif len(record.profiles) == 1:
        profile = next(iter(record.profiles.values()))
    else:
        raise BatchFailure(EXIT_USAGE, f"pass --entry: cluster {record.name} offers the job profiles {offered}")
    if not profile.image:
        raise BatchFailure(EXIT_NOT_FOUND, f"the team settings record job profile {profile.id} on {record.name} "
                                           "without its image",
                           hint="Run pai edh init --refresh (it records the profiles).")
    return profile


def _positive(value, flag: str) -> float:
    if value is None or value <= 0:
        raise BatchFailure(EXIT_USAGE, f"{flag} must be a positive number")
    return value


def resolve_shape(record: eks.ClusterRecord, profile: eks.Profile, gpus, cpus, memory_gb, instance_type,
                  out) -> dict:
    """GPUs, cpu, memory and the instance type, within the profile's bounds."""
    count = profile.gpus
    if gpus is not None:
        if gpus < 1:
            raise BatchFailure(EXIT_USAGE, "--gpus must be at least 1: the EKS front door runs GPU jobs only")
        if profile.gpus is not None and gpus != profile.gpus:
            raise BatchFailure(EXIT_USAGE, f"--gpus {gpus}: job profile {profile.id} runs with exactly {profile.gpus} "
                                           "GPU(s), and the front door refuses any other count")
        count = gpus
    count = count or 1
    per_node = record.gpus_per_node(profile.pool)
    if per_node and count > per_node:
        raise BatchFailure(EXIT_USAGE, f"{count} GPU(s) do not fit the nodes of pool {profile.pool} ({per_node} each)")
    limits = record.limits
    max_cpu, max_memory = limits.get("max_cpu"), limits.get("max_memory_gib")
    cpu, memory = profile.cpu, profile.memory_gib
    if cpus is not None:
        cpu = _positive(cpus, "--cpus")
        if max_cpu and cpu > max_cpu:
            raise BatchFailure(EXIT_USAGE, f"--cpus {cpus:g} is above the front door's limit of {max_cpu:g} CPUs")
    if memory_gb is not None:
        memory = _positive(memory_gb, "--memory-gb")
        if profile.memory_gib and memory < profile.memory_gib:
            raise BatchFailure(EXIT_USAGE, f"--memory-gb {memory_gb:g} is below job profile {profile.id}'s "
                                           f"{profile.memory_gib:g} GiB, which is also its minimum")
        if max_memory and memory > max_memory:
            raise BatchFailure(EXIT_USAGE, f"--memory-gb {memory_gb:g} is above the front door's limit of "
                                           f"{max_memory:g} GiB")
    if (cpus is not None and profile.cpu and cpu > profile.cpu) or \
            (memory_gb is not None and profile.memory_gib and memory > profile.memory_gib):
        out.warn(f"a larger shape than job profile {profile.id}'s may not fit a node of pool {profile.pool}; such a "
                 "job waits until its deadline")
    types = record.pool_types(profile.pool)
    if instance_type:
        if not eks.INSTANCE_TYPE_RE.match(instance_type):
            raise BatchFailure(EXIT_USAGE, f"--instance-type {instance_type!r} is not an EC2 instance type")
        if types and instance_type not in types:
            raise BatchFailure(EXIT_USAGE, f"--instance-type {instance_type} is not in node pool {profile.pool} of "
                                           f"{record.name} ({', '.join(types)}); the front door refuses other types")
        if not types:
            out.warn("the team settings do not list the node pool's instance types; the front door refuses a type "
                     "outside the pool")
    return {"gpus": count, "cpu": eks._number(cpu), "memory_gib": eks._number(memory),
            "instance_type": instance_type or None, "pool_types": types}


def parse_env(pairs, profile: eks.Profile, out) -> list:
    """``--env NAME=VALUE`` items: the profile's settings only, never secrets or names the front door manages."""
    items, seen, warned = [], set(), False
    allowed = profile.allowed_env
    for pair in pairs or ():
        name, sep, value = str(pair).partition("=")
        if not sep or not name:
            raise BatchFailure(EXIT_USAGE, f"--env {pair!r}: use NAME=VALUE")
        if not eks.ENV_NAME_RE.match(name):
            raise BatchFailure(EXIT_USAGE, f"--env {name!r} is not a valid environment variable name")
        problem = eks.secret_problem(name, value)
        if problem:
            raise BatchFailure(EXIT_USAGE, f"--env {problem}",
                               hint="Secrets never go to EDH's EKS jobs; the front door gives jobs no secret.")
        if name == "PAI_EDH_PROFILE":
            raise BatchFailure(EXIT_USAGE, "--env PAI_EDH_PROFILE: choose the profile with --entry")
        if name == "PAI_EDH_TIMEOUT_SECONDS":
            raise BatchFailure(EXIT_USAGE, "--env PAI_EDH_TIMEOUT_SECONDS: set the run time with --timeout")
        if name in eks.POLICY_ENV:
            raise BatchFailure(EXIT_USAGE, f"--env {name}: the front door sets it for every job")
        listed = allowed is not None and name in allowed
        if name.startswith(eks.RESERVED_PREFIXES) and not listed:
            raise BatchFailure(EXIT_USAGE, f"--env {name}: names starting with AWS_, NVIDIA_ or PAI_ are reserved, "
                                           "and the front door drops them")
        if allowed is not None and not listed and not profile.allow_unlisted_env:
            raise BatchFailure(EXIT_USAGE, f"--env {name} is not a setting of job profile {profile.id} (it offers: "
                                           f"{', '.join(allowed) or 'none'}); the front door refuses other names")
        if allowed is None and not warned:
            warned = True
            out.warn(f"the team settings do not record which settings job profile {profile.id} offers; the front door "
                     "refuses names it does not offer")
        if name in seen:
            raise BatchFailure(EXIT_USAGE, f"--env {name} is given twice")
        seen.add(name)
        items.append({"name": name, "value": value})
    return items


def parse_json_list(text: str | None, flag: str) -> list | None:
    if text is None:
        return None
    try:
        value = json.loads(text)
    except ValueError:
        raise BatchFailure(EXIT_USAGE, f"{flag} must be a JSON list of strings, for example '[\"python\", \"run.py\"]'"
                           ) from None
    if not isinstance(value, list) or not value or not all(isinstance(v, str) for v in value):
        raise BatchFailure(EXIT_USAGE, f"{flag} must be a non-empty JSON list of strings")
    return value


def resolve_timeout(profile: eks.Profile, text: str | None) -> int | None:
    limit = profile.max_runtime_s
    if text is None:
        return profile.default_runtime_s or limit
    seconds = batch._seconds(text, "s", "--timeout")
    if seconds < eks.MIN_TIMEOUT_SECONDS:
        raise BatchFailure(EXIT_USAGE, f"--timeout must be at least {eks.MIN_TIMEOUT_SECONDS} seconds")
    if limit and seconds > limit:
        raise BatchFailure(EXIT_USAGE, f"--timeout {_human(seconds)} is above job profile {profile.id}'s limit of "
                                       f"{_human(limit)}")
    if seconds > eks.MAX_TIMEOUT_SECONDS:
        raise BatchFailure(EXIT_USAGE, f"--timeout must be at most {_human(eks.MAX_TIMEOUT_SECONDS)}")
    return seconds


def portal_list_url(settings, client, namespace: str) -> str | None:
    base = batch._portal_base(settings, client)
    return f"{base}/containers/eks/list?namespace={namespace}" if base else None


# =============================================================================================================
# Logs (CloudWatch, with the caller's own credentials, when the front door ships them)
# =============================================================================================================

def pod_stream_matcher(job_name: str):
    """Matches the log streams of a Job's pods (``<job name>-<5 characters>``), and no other Job's."""
    return re.compile(r"(?<![a-z0-9-])" + re.escape(job_name) + r"-[a-z0-9]{5}(?![a-z0-9-])")


def _log_text(message: Any) -> str:
    text = str(message or "")
    if text.startswith("{"):
        try:
            record = json.loads(text)
        except ValueError:
            record = None
        if isinstance(record, Mapping) and isinstance(record.get("log"), str):
            text = record["log"]
    return text.rstrip("\n")


def read_log_events(logs, group: str, job_name: str, start_ms: int, prefix: str | None, seen: set,
                    out=None) -> list:
    """New events of the Job's pod streams since ``start_ms`` (``logs:FilterLogEvents`` only), oldest first."""
    matcher = pod_stream_matcher(job_name)
    kwargs: dict = {"logGroupName": group, "startTime": max(0, int(start_ms))}
    if prefix:
        kwargs["logStreamNamePrefix"] = f"{prefix}{job_name}-"
    events, pages = [], 0
    try:
        while True:
            reply = logs.filter_log_events(**kwargs)
            pages += 1
            for event in reply.get("events") or []:
                stream = str(event.get("logStreamName") or "")
                key = event.get("eventId") or (stream, event.get("timestamp"), event.get("message"))
                if key in seen or not matcher.search(stream):
                    continue
                seen.add(key)
                events.append(event)
            token = reply.get("nextToken")
            if not token or pages >= MAX_LOG_PAGES or len(events) >= MAX_LOG_EVENTS:
                if token and out is not None:
                    out.warn("stopped reading after the first part of the log group's events; open the console link "
                             "for the rest")
                break
            kwargs["nextToken"] = token
    except Exception as exc:  # noqa: BLE001 - AWS errors become exit codes
        try:
            code = str(exc.response["Error"]["Code"])  # botocore ClientError
        except (AttributeError, KeyError, TypeError):
            code = ""
        if code in ("AccessDeniedException", "AccessDenied", "UnrecognizedClientException", "ExpiredTokenException"):
            raise BatchFailure(EXIT_AUTH, f"CloudWatch Logs refused the read ({code})",
                               hint=f"Your AWS identity needs logs:FilterLogEvents on {group}.") from None
        if code == "ResourceNotFoundException":
            raise BatchFailure(EXIT_NOT_FOUND, f"log group {group} does not exist",
                               hint="The PAI administrator checks the front door's log shipping (edh-on-aws/eks).") \
                from None
        if code:
            raise BatchFailure(EXIT_EDH, f"CloudWatch Logs error {code}") from None
        raise BatchFailure(EXIT_TRANSPORT, f"cannot read CloudWatch Logs ({type(exc).__name__})") from None
    events.sort(key=lambda e: (e.get("timestamp") or 0, str(e.get("eventId") or "")))
    return events


def _without_log_group(job: Mapping, settings, client) -> list:
    portal = portal_list_url(settings, client, job["namespace"])
    steps = [f"The EKS front door of cluster {job['cluster']} ships no job logs to CloudWatch (the team settings "
             "record no log group for it).",
             f"With your own access to the cluster (the front door's read-only viewer access): kubectl logs -n "
             f"{job['namespace']} job/{job['name']}. Pods stay until the job's retention time ends (one day by "
             "default).",
             f"For a catalog run with the run contract: pai edh runs logs {job['name']} (redacted logs in the run "
             "records)."]
    if portal:
        steps.append(f"Status in the EDH portal: {portal} (Job Info).")
    return steps


def _with_log_group(job: Mapping, group: str, console_url: str | None) -> list:
    steps = [f"Open the log group in the CloudWatch console (needs AWS console access): {console_url}" if console_url
             else f"Open log group {group} in the CloudWatch console of the cluster's Region.",
             f"Or run this command again with AWS credentials that allow logs:FilterLogEvents on {group} (for "
             "example set AWS_PROFILE, or edh.awsProfile in config.json)."]
    steps.append(f"The job's streams are those of its pods, named {job['name']}-<5 characters>.")
    return steps


# =============================================================================================================
# Projections for humans
# =============================================================================================================

def _jobs_table(views: list) -> None:
    batch._table([dict(v, gpus=v["gpus"] if v["gpus"] is not None else "-", profile=v["profile"] or "-",
                       duration=_human(v["duration_seconds"]),
                       reason=(v["reason"] or "") if v["state"] == "Failed" else "")
                  for v in views],
                 [("name", "NAME"), ("state", "STATE"), ("cluster", "CLUSTER"), ("profile", "PROFILE"),
                  ("gpus", "GPUS"), ("created_at", "CREATED"), ("duration", "DURATION"), ("reason", "REASON")])


def job_hints(view: Mapping, now: datetime | None = None) -> list:
    hints = []
    created = eks.parse_time(view.get("created_at"))
    waited = ((now or _now()) - created).total_seconds() if created else 0
    if view.get("state") in ("Pending", "Starting") and waited >= eks.PENDING_HINT_SECONDS:
        hints.append(f"{view['state'].lower()} for {_human(int(waited))}: usually capacity (no free GPU node yet), the "
                     "autoscaler, or the namespace's GPU quota (finished jobs count until their retention time ends)")
    problems = eks.shape_problems(view)
    if problems:
        hints.append(f"the front door's job shape is missing ({'; '.join(problems)}): cancel the job and ask the PAI "
                     "administrator to check the front door (pai edh doctor --aws)")
    if view.get("state") == "Failed" and view.get("reason") == "DeadlineExceeded":
        hints.append("the job reached its deadline (its run time plus the start-up allowance): pass a longer --timeout "
                     "within the profile's limit, or use a larger profile")
    return hints


# =============================================================================================================
# Commands
# =============================================================================================================

@click.group(name="eks")
def eks_group():
    """GPU jobs on PAI's EKS clusters through EDH (Amazon EKS Containers).

    Submit, follow and cancel jobs with your EDH login: no AWS credentials needed. EDH records you as the owner of
    every job and shows you only your own jobs. A PAI cluster runs EDH's jobs only through the PAI EKS front door
    (edh-on-aws/eks, Kubernetes 1.36 or later); your team's settings (edh.eks, from `pai edh init`) say what each
    cluster offers. For catalog entries, `pai edh run <entry>` is the everyday way.

    \b
    Quick start:
      pai edh eks clusters
      pai edh eks submit --entry gpu-check
      pai edh eks list
      pai edh eks logs <name> --follow
    """


@eks_group.command("clusters")
@_json_option
@click.pass_context
def clusters_cmd(ctx, as_json):
    """List the EKS clusters EDH shows you, and what your team's settings record about each."""

    def body(out, settings, client):
        team = eks.team_settings(settings)
        visible = eks.visible_clusters(client)
        rows = cluster_rows(settings, team, visible)
        problem = eks.user_label_problem(_user(settings, client))
        if problem:
            out.warn(problem)
        if not visible:
            out.warn("no EKS cluster is visible to this EDH cluster")
        for row in rows:
            if row["status"] == "not-approved":
                out.warn(f"cluster {row['name']} is visible to EDH but is not one of your team's EKS front doors: "
                         f"{row['reason']}")
        if len(visible) > VISIBLE_WARNING:
            out.warn(f"{len(visible)} EKS clusters are visible: each one that EDH cannot reach fails every EKS "
                     "listing; the PAI administrator exposes only clusters in use")
        data = {"clusters": rows, "visible": visible, "default_cluster": team.default_cluster,
                "edh_cluster_id": getattr(settings, "cluster_id", None)}

        def human(d):
            if d["clusters"]:
                _clusters_table(d["clusters"])
                for row in d["clusters"]:
                    if row["reason"] and row["status"] != "not-approved":  # not-approved: already a warning
                        click.echo(f"{row['name']}: {row['reason']}", err=True)
            if not d["visible"]:
                click.echo(NO_CLUSTER_HINT, err=True)
            elif not any(r["status"] == "ready" for r in d["clusters"]):
                click.echo(NOT_APPROVED_HINT, err=True)

        return data, human

    _run(ctx, "eks.clusters", as_json, body)


@eks_group.command("submit")
@click.option("--entry", metavar="ID", help="Job profile to run (a catalog entry id), as `pai edh eks clusters` lists.")
@click.option("--image", metavar="IMAGE", help="Choose the profile by its image (repository[:tag|@digest]); the front "
                                               "door runs profile images only.")
@click.option("--cluster", metavar="NAME", help="EKS cluster. Default: edh.eks.defaultCluster, or the only front door.")
@click.option("--name", "job_name", metavar="NAME",
              help="Job name: 1-51 lowercase letters, digits and '-'. Default: <entry>-<user>-<yymmdd>-<hhmmss>.")
@click.option("--gpus", type=int, help="GPUs (the profile's count; the front door runs exactly that).")
@click.option("--cpus", type=float, help="CPUs. Default: the profile's.")
@click.option("--memory-gb", type=float, help="Memory in GiB. Default: the profile's, which is also the minimum.")
@click.option("--instance-type", metavar="TYPE", help="One instance type of the profile's node pool. Default: any.")
@click.option("--env", "env_pairs", multiple=True, metavar="NAME=VALUE",
              help="A setting the profile offers; repeatable. Never secrets: EDH logs every value.")
@click.option("--command", "command_text", metavar="JSON",
              help="Command as a JSON list (only for profiles that allow it).")
@click.option("--args", "args_text", metavar="JSON", help="Arguments as a JSON list (only for profiles that allow it).")
@click.option("--timeout", "timeout_text", metavar="DURATION",
              help="Maximum run time such as 30m or 2h. Default: the profile's; at most its limit.")
@click.option("--dry-run", is_flag=True, help="Resolve read-only and print the exact request; submit nothing.")
@click.option("--yes", is_flag=True, help="Do not ask for confirmation.")
@_json_option
@click.pass_context
def submit_cmd(ctx, entry, image, cluster, job_name, gpus, cpus, memory_gb, instance_type, env_pairs, command_text,
               args_text, timeout_text, dry_run, yes, as_json):
    """Submit a GPU job through EDH to a PAI EKS cluster."""

    def body(out, settings, client):
        if entry is not None and not eks.PROFILE_RE.match(entry):
            raise BatchFailure(EXIT_USAGE, f"--entry {entry!r} is not a job profile id")
        if job_name is not None:
            eks.check_job_name(job_name)
        eks.check_user_label(getattr(settings, "user", None))
        team = eks.team_settings(settings)
        sessions: dict = {}
        visible = eks.visible_clusters(client)
        user = _user(settings, client)
        eks.check_user_label(user)  # the token's user: EDH writes it into every Job's labels
        record = resolve_cluster(team, visible, cluster, settings, sessions)
        profile = resolve_profile(record, entry, image)
        namespace = eks.check_namespace(record.namespace)
        shape = resolve_shape(record, profile, gpus, cpus, memory_gb, instance_type, out)
        env = parse_env(env_pairs, profile, out)
        command = parse_json_list(command_text, "--command")
        args = parse_json_list(args_text, "--args")
        if (command is not None or args is not None) and not profile.allow_command:
            raise BatchFailure(EXIT_USAGE, f"job profile {profile.id} runs a fixed command: --command and --args are "
                                           "refused (the front door would refuse the job)")
        timeout = resolve_timeout(profile, timeout_text)
        name = job_name or eks.default_job_name(profile.id, user, _now())
        run_id = next((i["value"] for i in env if i["name"] == "PAI_RUN_ID"), None)
        if run_id is not None and run_id != name:
            raise BatchFailure(EXIT_USAGE, f"--env PAI_RUN_ID must equal the job name ({name}); the front door refuses "
                                           "any other value")
        items = [{"name": "PAI_EDH_PROFILE", "value": profile.id}]
        if timeout:
            items.append({"name": "PAI_EDH_TIMEOUT_SECONDS", "value": str(timeout)})
        form = eks.build_job_form(cluster=record.name, namespace=namespace, image=profile.image, job_name=name,
                                  gpus=shape["gpus"], cpu=shape["cpu"], memory_gib=shape["memory_gib"], args=args,
                                  env=items + env, command=command, instance_type=shape["instance_type"])

        price_type = shape["instance_type"] or (shape["pool_types"][0] if shape["pool_types"] else None)
        region = record.profile_region(profile) or getattr(settings, "region", None)
        price = None
        if price_type:
            reasons: list = []
            quote = price_quote(price_type, region, settings, client, reasons)
            if quote is not None:
                price = dict(quote.view(), max_amount=round(quote.usd * timeout / 3600, 2) if timeout else None)
            else:
                out.warn(pricing.unknown_warning(price_type, reasons))

        types = shape["pool_types"]
        out.info(f"Cluster     {record.name}  (namespace {namespace}, Kubernetes "
                 f"{record.kubernetes_version or 'version not recorded'})")
        out.info(f"Profile     {profile.id}  ({shape['gpus']} GPU, {shape['cpu'] or 'default'} CPUs, "
                 f"{shape['memory_gib'] or 'default'} GiB; pool {profile.pool or '?'}"
                 + (f": {', '.join(types)})" if types else ")"))
        out.info(f"Image       {batch._short_image(profile.image)}")
        out.info(f"Job name    {name}")
        if timeout:
            out.info(f"Run time    at most {_human(timeout)}; the job then ends at its deadline")
        out.info(f"Environment {', '.join(i['name'] for i in items + env)}")
        if command or args:
            out.info(f"Command     {' '.join(shlex.quote(a) for a in (command or []) + (args or []))}")
        if price:
            cap = f"; at most about ${price['max_amount']:.2f} for {_human(timeout)}" if price.get("max_amount") else ""
            out.info(f"Cost        about ${price['amount']:.2f}/h On-Demand for the node{cap}. A node may first have "
                     "to start: the pool scales up from zero.")
        data = {"name": name, "cluster": record.name, "namespace": namespace, "profile": profile.id,
                "image": profile.image, "gpus": shape["gpus"], "cpu": shape["cpu"], "memory_gib": shape["memory_gib"],
                "instance_type": shape["instance_type"], "timeout_seconds": timeout,
                "env_keys": [i["name"] for i in items + env], "price": price, "owner": user}
        if dry_run:
            data.update({"dry_run": True, "request": {"method": "POST", "path": eks.JOB_PATH, "form": form}})

            def human_dry(d):
                click.echo(json.dumps(d["request"], indent=2))
                out.info("Dry run: nothing was submitted.")

            return data, human_dry

        batch._confirm(out, yes, "Submit this job?")
        reply = eks.submit_job(client, settings, form)
        for warning in reply.get("warnings") or []:
            out.warn(warning)
        where = f" --cluster {record.name}" if len(visible) > 1 else ""
        data.update({"uid": reply.get("uid"), "verified": reply.get("verified"),
                     "portal_url": portal_list_url(settings, client, namespace),
                     "next_steps": [f"pai edh eks show {name}{where}", f"pai edh eks logs {name}{where} --follow"]})

        def human(d):
            click.echo(d["name"])
            out.info(f"Submitted {d['name']} to {d['cluster']}. Follow it with: {d['next_steps'][1]}")
            if d.get("portal_url"):
                out.info(f"In the EDH portal: {d['portal_url']}")

        return data, human

    _run(ctx, "eks.submit", as_json, body)


@eks_group.command("list")
@click.option("--since", "since_text", default="48h", show_default=True, metavar="DURATION",
              help="Jobs created within this window (EDH keeps finished jobs for their retention time).")
@click.option("--cluster", metavar="NAME", help="Only jobs on this cluster.")
@click.option("--status", type=click.Choice(eks.STATES, case_sensitive=False), help="Only jobs in this state.")
@click.option("--watch", is_flag=True, help="Repeat at least every 60 s until interrupted (JSON Lines with --json).")
@click.option("--interval", default=MIN_WATCH_SECONDS, show_default=True, type=int,
              help="Seconds between --watch polls (minimum 60).")
@_json_option
@click.pass_context
def list_cmd(ctx, since_text, cluster, status, watch, interval, as_json):
    """List your own EKS jobs, newest first."""

    def body(out, settings, client):
        since = batch._since(since_text)
        wanted = next((s for s in eks.STATES if status and s.lower() == status.lower()), None)

        def fetch() -> list:
            cutoff = _now() - timedelta(seconds=since)
            views = []
            for view in eks.own_jobs(client, settings):
                created = eks.parse_time(view.get("created_at"))
                if created is not None and created < cutoff:
                    continue
                if cluster and view.get("cluster") != cluster:
                    continue
                if wanted and view.get("state") != wanted:
                    continue
                views.append(view)
            return views

        if not watch:
            views = fetch()
            if not views:
                out.info(f"No EKS jobs found that were created in the last {_human(since)}. EDH lists only your own "
                         "jobs; an empty answer can also mean that EDH could not list a cluster (pai edh doctor).")
            return {"jobs": views, "since_seconds": since}, (lambda d: _jobs_table(d["jobs"]))
        pause = max(MIN_WATCH_SECONDS, interval or MIN_WATCH_SECONDS)
        try:
            while True:
                views = fetch()
                if out.as_json:
                    out.emit_line({"jobs": views, "since_seconds": since})
                else:
                    click.echo(f"--- {eks.iso(_now())}")
                    _jobs_table(views)
                _sleep(pause)
        except KeyboardInterrupt:
            raise BatchFailure(EXIT_INTERRUPTED, "interrupted; nothing was cancelled") from None

    _run(ctx, "eks.list", as_json, body)


def _find(client, settings, name: str, cluster: str | None) -> dict:
    eks.check_job_name(name, "NAME")
    if cluster:
        eks.check_cluster_name(cluster)
    job = eks.find_job(eks.own_jobs(client, settings), name, cluster)
    if job is None:
        raise BatchFailure(EXIT_NOT_FOUND, f"job {name} is not among your current EKS jobs",
                           hint="EDH lists only your own jobs, and removes finished jobs after their retention time "
                                "(one day by default). List them: pai edh eks list")
    return job


@eks_group.command("show")
@click.argument("name")
@click.option("--cluster", metavar="NAME", help="The job's cluster (when several of your jobs share the name).")
@_json_option
@click.pass_context
def show_cmd(ctx, name, cluster, as_json):
    """Show one of your EKS jobs: state, shape, conditions and hints."""

    def body(out, settings, client):
        job = _find(client, settings, name, cluster)
        view = dict(job, hints=job_hints(job))

        def human(v):
            for key in ("name", "state", "reason", "message", "cluster", "namespace", "profile", "owner", "uid",
                        "created_at", "started_at", "completed_at"):
                if v.get(key) is not None:
                    click.echo(f"{key.replace('_', ' '):<16}{v[key]}")
            if v["duration_seconds"] is not None:
                click.echo(f"{'duration':<16}{_human(v['duration_seconds'])}")
            click.echo(f"{'image':<16}{batch._short_image(v['image'])}")
            click.echo(f"{'gpus':<16}{v['gpus'] if v['gpus'] is not None else 'none (no GPU limit)'}")
            click.echo(f"{'cpu / memory':<16}{v['cpu'] or '?'} / {v['memory'] or '?'}")
            click.echo(f"{'service account':<16}{v['service_account'] or 'default'}")
            click.echo(f"{'pool':<16}{v['pool'] or '-'}" + (f" ({v['instance_type']})" if v["instance_type"] else ""))
            if v["deadline_seconds"]:
                click.echo(f"{'deadline':<16}{_human(v['deadline_seconds'])}")
            click.echo(f"{'pods':<16}active {v['active']}, ready {v['ready'] if v['ready'] is not None else '?'}, "
                       f"succeeded {v['succeeded']}, failed {v['failed']}")
            if v["pod_ips"]:
                click.echo(f"{'pod addresses':<16}{', '.join(v['pod_ips'])}")
            for condition in v["conditions"]:
                click.echo(f"{'condition':<16}{condition['type']}={condition['status']} {condition['reason'] or ''} "
                           f"{condition['message'] or ''}".rstrip())
            if v["env_keys"]:
                click.echo(f"{'environment':<16}{', '.join(v['env_keys'])}")
            for hint in v["hints"]:
                click.echo(f"hint: {hint}", err=True)

        return view, human

    _run(ctx, "eks.show", as_json, body)


@eks_group.command("logs")
@click.argument("name")
@click.option("--cluster", metavar="NAME", help="The job's cluster (when several of your jobs share the name).")
@click.option("--follow", is_flag=True, help="Keep printing new lines until the job ends.")
@click.option("--print-link", is_flag=True, help="Only print where to view the logs.")
@_json_option
@click.pass_context
def logs_cmd(ctx, name, cluster, follow, print_link, as_json):
    """Print a job's logs (CloudWatch Logs with your AWS credentials), or where to view them."""

    def body(out, settings, client):
        job = _find(client, settings, name, cluster)
        team = eks.team_settings(settings)
        record = team.clusters.get(job["cluster"] or "")
        group = record.log_group if record else None
        region = (record.region if record else None) or getattr(settings, "region", None) or \
            eks.registry_region(job.get("image"))
        console_url = batch._console_url(region, group, None) if group and region else None
        data = {"name": job["name"], "cluster": job["cluster"], "namespace": job["namespace"], "state": job["state"],
                "log_group": group, "console_url": console_url, "events": [], "aws_credentials": False}
        if group is None:
            out.warn(f"the EKS front door of cluster {job['cluster']} ships no job logs to CloudWatch")
            data["how_to_view"] = _without_log_group(job, settings, client)
            return data, (lambda d: [click.echo(f"{i}. {s}") for i, s in enumerate(d["how_to_view"], 1)])
        session = None if print_link or not region else eks.aws_session(settings, region)
        if session is None:
            if not print_link:
                out.warn("no AWS credentials found, so the CLI cannot read CloudWatch Logs")
            data["how_to_view"] = _with_log_group(job, group, console_url)

            def human_link(d):
                click.echo(f"Log group   {d['log_group']}")
                for i, step in enumerate(d["how_to_view"], 1):
                    click.echo(f"{i}. {step}")

            return data, human_link
        data["aws_credentials"] = True
        logs = session.client("logs", region_name=region)
        created = eks.parse_time(job.get("created_at")) or _now()
        start_ms = int(created.timestamp() * 1000) - 60_000
        seen: set = set()
        state, current = job["state"], job
        last_check = _monotonic()
        try:
            while True:
                events = read_log_events(logs, group, job["name"], start_ms, record.log_stream_prefix, seen, out)
                for event in events:
                    stamp = datetime.fromtimestamp((event.get("timestamp") or 0) / 1000, tz=timezone.utc)
                    line = {"timestamp": eks.iso(stamp), "stream": event.get("logStreamName"),
                            "message": batch._scrub(_log_text(event.get("message")))}
                    start_ms = max(start_ms, int(event.get("timestamp") or 0))
                    if follow and out.as_json:
                        out.emit_line({"name": job["name"], "event": line})
                    elif out.as_json:
                        data["events"].append(line)
                    else:
                        click.echo(line["message"])
                if not follow or (not events and state in eks.FINAL_STATES):
                    break
                _sleep(LOG_POLL_SECONDS)
                if _monotonic() - last_check >= MIN_WATCH_SECONDS:
                    last_check = _monotonic()
                    fresh = eks.find_job(eks.own_jobs(client, settings), job["name"], job["cluster"])
                    if fresh is not None:
                        current, state = fresh, fresh["state"]
        except KeyboardInterrupt:
            raise BatchFailure(EXIT_INTERRUPTED, "interrupted; nothing was cancelled") from None
        data["state"] = state
        if follow:
            out.streamed = True
            if state == "Failed":
                raise BatchFailure(EXIT_RUN_FAILED, f"job {job['name']} failed ({current.get('reason') or 'failed'})",
                                   kind=current.get("kind") or "exit-code", data=data,
                                   hint=f"Details: pai edh eks show {job['name']}")
        return data, None

    _run(ctx, "eks.logs", as_json, body)


@eks_group.command("cancel")
@click.argument("name")
@click.option("--cluster", metavar="NAME", help="The job's cluster (when several of your jobs share the name).")
@click.option("--yes", is_flag=True, help="Do not ask for confirmation.")
@_json_option
@click.pass_context
def cancel_cmd(ctx, name, cluster, yes, as_json):
    """Cancel (delete) one of your EKS jobs and its pods."""

    def body(out, settings, client):
        # Only a job found in the caller's own listing is ever deleted: EDH lists only the caller's jobs and checks
        # the owner again when it deletes.
        job = _find(client, settings, name, cluster)
        data = {"name": job["name"], "cluster": job["cluster"], "namespace": job["namespace"],
                "previous_state": job["state"], "cancelled": False}
        if job["state"] in eks.FINAL_STATES:
            out.info(f"Job {name} already {job['state'].lower()}; nothing to cancel (EDH removes it after its "
                     "retention time).")
            return data, None
        out.info(f"Job {name} on {job['cluster']} is {job['state']}.")
        batch._confirm(out, yes, "Cancel this job? Its pods stop and it is removed.")
        eks.cancel_job(client, settings, cluster=job["cluster"], namespace=job["namespace"], name=job["name"],
                       job=job)
        data["cancelled"] = True
        return data, (lambda d: out.info(f"Cancelled {d['name']}."))

    _run(ctx, "eks.cancel", as_json, body)


@eks_group.command("images")
@click.option("--all", "show_all", is_flag=True, help="Every visible repository, not only your team's job profiles'.")
@_json_option
@click.pass_context
def images_cmd(ctx, show_all, as_json):
    """List the images of EDH's container catalogue that your team's EKS job profiles run."""

    def body(out, settings, client):
        reply = client.request("GET", eks.ECR_PATH)  # never with a query parameter
        if reply in (None, ""):
            reply = {}
        if not isinstance(reply, Mapping):
            raise BatchFailure(EXIT_EDH, "unexpected EDH reply for the container images: expected an object keyed by "
                                         "repository", stage="edh")
        team = eks.team_settings(settings)
        users: dict = {}
        for record in team.clusters.values():
            for profile in record.profiles.values():
                if profile.image:
                    users.setdefault(eks.repository_of(profile.image), []).append(profile)
        if not users and not show_all:
            out.warn("your team's settings record no EKS job profile, so every visible repository is listed")
        rows = []
        for repository in sorted(reply):
            if users and not show_all and repository not in users:
                continue
            for image in reply.get(repository) or []:
                if not isinstance(image, Mapping):
                    continue
                digest, tag = str(image.get("imageDigest") or ""), image.get("imageTag")
                profiles = sorted({p.id for p in users.get(repository, [])
                                   if (p.image and p.image.endswith(f"@{digest}")) or
                                   (tag and p.tag_uri and p.tag_uri.endswith(f":{tag}"))})
                rows.append({"repository": repository, "tag": tag, "digest": digest or None,
                             "uri": image.get("imageUri"), "pushed_at": image.get("pushedAt"),
                             "size_mb": image.get("imageSizeInMB"), "profiles": profiles})
        rows.sort(key=lambda r: str(r["pushed_at"] or ""), reverse=True)        # newest first ...
        rows.sort(key=lambda r: (r["repository"], not r["profiles"]))           # ... per repository, profiles first

        def human(d):
            batch._table([dict(r, digest=(r["digest"] or "")[:19], tag=r["tag"] or "(untagged)",
                               profiles=", ".join(r["profiles"]) or "-", size_mb=r["size_mb"])
                          for r in d["images"]],
                         [("repository", "REPOSITORY"), ("tag", "TAG"), ("digest", "DIGEST"), ("pushed_at", "PUSHED"),
                          ("size_mb", "SIZE MB"), ("profiles", "PROFILES")])
            if not d["images"]:
                out.info("No image found. The PAI administrator tags the PAI repositories visible for EDH.")

        return {"images": rows, "profile_repositories": sorted(users)}, human

    _run(ctx, "eks.images", as_json, body)


def register(group: click.Group) -> None:
    """Add ``eks`` to the ``pai edh`` group."""
    group.add_command(eks_group)
