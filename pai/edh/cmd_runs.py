"""``pai edh runs``: list, show, watch, read the logs and artifacts of, cancel, rerun and keep catalog runs.

RUN is any of:

- a run id (``isaac-lab-ppo-261218-091205-7f3a``) or a unique prefix of one;
- an AWS Batch job id, or an EKS job name;
- ``@last``: your newest run; ``@last:<entry>``: your newest run of that entry that succeeded.

Resolution order: this computer's run records (``<state dir>/runs/``, written by ``pai edh run``), then EDH's
owner-filtered listing with your token (the last 7 days: AWS Batch keeps finished jobs about that long, EDH's EKS front
door one day), then the run-records index in S3 (``v1/index/<yyyy-mm>/<entry>/<run id>.json``, written by the run
contract inside the job; it needs your own AWS credentials or the desktop read grant). Portal runs have the run id
``<entry>-j<first 12 hex of the job id>``.

Who may do what:

- ``cancel`` acts only on a job found in your own EDH listing, and EDH checks the owner again when it terminates it;
- records and artifacts are read with your own AWS credentials (or the desktop read grant); a record's owner is display
  data and never decides access;
- ``keep`` copies a run's outputs server-side into the versioned models bucket with your own credentials, so the
  outputs outlive the checkpoints bucket's 14-day expiry. It needs a write grant on ``<models bucket>/edh-runs/*``.

Settings (``edh.runs``, written by ``pai edh init --refresh``; all optional, the deployed definitions' run contract
also names the buckets): ``recordsBucket``, ``outputsBucket``, ``modelsBucket``, ``outputsExpireDays`` (default 14).

Exit codes as for ``pai edh run``; ``watch`` and ``logs --follow`` exit 10 when the run failed and 130 on Ctrl-C
(nothing is cancelled).
"""

from __future__ import annotations

import json
import math
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Mapping

import click

from pai.edh import cmd_batch as batch
from pai.edh import cmd_run as run

BatchFailure = batch.BatchFailure
EXIT_USAGE = batch.EXIT_USAGE
EXIT_AUTH = batch.EXIT_AUTH
EXIT_NOT_FOUND = batch.EXIT_NOT_FOUND
EXIT_EDH = batch.EXIT_EDH
EXIT_CONFLICT = batch.EXIT_CONFLICT
EXIT_RUN_FAILED = batch.EXIT_RUN_FAILED
EXIT_INTERRUPTED = batch.EXIT_INTERRUPTED

RESOLVE_HOURS = 168               # EDH's listing window for resolving a RUN (Batch keeps finished jobs ~7 days)
MAX_LIST_HOURS = 24 * 90
MAX_INDEX_OBJECTS = 300
MAX_LOG_BYTES = 64 * 1024 * 1024
LOG_POLL_SECONDS = 15
STATES = ("submitted", "pending", "runnable", "starting", "running", "succeeded", "failed", "timed-out", "cancelled",
          "lost")
FINAL = ("succeeded", "failed", "timed-out", "cancelled", "lost")
SOURCES = ("cli", "portal", "local", "pipeline")
_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_RUN_ID_PARTS = re.compile(r"^(?P<entry>[a-z][a-z0-9-]*?)-(?:(?P<date>\d{6})-\d{6}-[0-9a-f]{4}|j[0-9a-f]{12})$")
_DENIED = ("cannot read the run records: logs and artifacts need AWS credentials, or the desktop read grant (one-time "
           "setup step OP-I3).")
_EKS_STATE = {"Succeeded": "succeeded", "Failed": "failed", "Running": "running", "Starting": "starting",
              "Pending": "pending"}

_json_option = click.option("--json", "as_json", is_flag=True, help="Print pai.edh/v1 JSON.")


# =============================================================================================================
# RUN references
# =============================================================================================================

@dataclass
class RunRef:
    run_id: str | None = None
    entry_id: str | None = None
    backend: str | None = None
    job_id: str | None = None
    name: str | None = None              # the EKS job name (equal to the run id for CLI runs)
    cluster: str | None = None
    namespace: str | None = None
    state: str | None = None
    created_at: datetime | None = None
    source: str | None = None
    owner: str | None = None
    record: dict | None = None           # this computer's run record
    job: dict | None = None              # EDH's Batch job description
    eks_job: dict | None = None
    index: dict | None = None            # the run-records index object

    def view(self, settings) -> dict:
        record = self.record or {}
        outputs = dict(record.get("outputs") or {})
        if not outputs.get("uri") and self.index and self.index.get("outputs_uri"):
            outputs["uri"] = self.index["outputs_uri"]
        if self.entry_id and self.run_id and not outputs.get("prefix"):
            outputs["prefix"] = f"{run.OUTPUTS_ROOT}{self.entry_id}/{self.run_id}/"
        outputs["expires_on"] = outputs.get("expires_on") or run.expires_on(self.created_at, settings)
        return {"run_id": self.run_id, "entry": self.entry_id, "backend": self.backend, "state": self.state,
                "source": self.source, "owner": self.owner, "created_at": run.iso(self.created_at),
                "job_id": self.job_id, "k8s_job": self.name, "cluster": self.cluster, "namespace": self.namespace,
                "label": record.get("label"), "preset": record.get("preset"), "outputs": outputs}


def portal_run_id(entry_id: str, job_id: str) -> str:
    """The run id the run contract derives for a portal run: ``<entry>-j<first 12 hex of the job id>``."""
    return f"{entry_id}-j{str(job_id).replace('-', '').lower()[:12]}"


def _job_env(job: Mapping) -> dict:
    return {str(e.get("name")): str(e.get("value", "")) for e in (job.get("container") or {}).get("environment") or []
            if isinstance(e, Mapping)}


def ref_from_job(job: Mapping, catalog) -> RunRef | None:
    """A catalog run from EDH's Batch job description, or None for a job that is not a catalog run."""
    env = _job_env(job)
    tags = job.get("tags") or {}
    entry_id = env.get("PAI_EDH_PROFILE") or tags.get("pai:workload")
    job_id = job.get("jobId")
    if entry_id not in catalog.entries or not job_id:
        return None
    run_id = env.get("PAI_RUN_ID") or portal_run_id(entry_id, job_id)
    if not run.RUN_ID_RE.match(run_id):
        return None
    return RunRef(run_id=run_id, entry_id=entry_id, backend="batch", job_id=job_id,
                  state=str(job.get("status") or "").lower() or None, created_at=run.parse_iso(job.get("createdAt")),
                  source="cli" if "PAI_RUN_ID" in env else "portal", owner=tags.get("edh:JobOwner"), job=dict(job))


def entry_of_run_id(run_id: str, catalog) -> str | None:
    match = _RUN_ID_PARTS.match(str(run_id or ""))
    return match.group("entry") if match and match.group("entry") in catalog.entries else None


def ref_from_eks(job: Mapping, catalog) -> RunRef | None:
    name = str(job.get("name") or "")
    entry_id = job.get("profile") if job.get("profile") in catalog.entries else entry_of_run_id(name, catalog)
    if not entry_id or not run.RUN_ID_RE.match(name):
        return None
    return RunRef(run_id=name, entry_id=entry_id, backend="eks", name=name, cluster=job.get("cluster"),
                  namespace=job.get("namespace"), state=_EKS_STATE.get(str(job.get("state")), None),
                  created_at=run.parse_iso(job.get("created_at")), source="cli", owner=job.get("owner"),
                  eks_job=dict(job))


def local_dir(record: Mapping | None) -> Path | None:
    """The run folder of a local run (``~/pai-runs/<run id>/``), from its record."""
    folder = ((record or {}).get("outputs") or {}).get("local_dir")
    return Path(str(folder)).expanduser() if folder else None


def local_status(record: Mapping | None) -> dict | None:
    """``status.json`` of a local run's folder (written when the container ended)."""
    folder = local_dir(record)
    if folder is None:
        return None
    try:
        data = json.loads((folder / "status.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def ref_from_record(record: Mapping) -> RunRef:
    backend = (record.get("backend") or {}).get("kind")
    edh = record.get("edh") or {}
    state = record.get("state")
    if backend == "local":  # no status yet: still running in its terminal, or stopped before it could write one
        state = (local_status(record) or {}).get("state")
    return RunRef(run_id=record.get("run_id"), entry_id=(record.get("entry") or {}).get("id"), backend=backend,
                  job_id=edh.get("job_id"), name=edh.get("k8s_job"),
                  cluster=(record.get("backend") or {}).get("cluster"),
                  namespace=(record.get("backend") or {}).get("namespace"),
                  state=state if state in STATES else None,
                  created_at=run.parse_iso(record.get("created_at")), source=(record.get("source") or {}).get("tool"),
                  owner=(record.get("owner") or {}).get("user"), record=dict(record))


def ref_from_index(item: Mapping) -> RunRef | None:
    run_id, entry_id = item.get("run_id"), item.get("entry")
    if not run.RUN_ID_RE.match(str(run_id or "")):
        return None
    state = item.get("state")
    return RunRef(run_id=run_id, entry_id=entry_id, backend=item.get("backend"), state=state if state in STATES else None,
                  created_at=run.parse_iso(item.get("created_at")), source=item.get("source"),
                  owner=(item.get("owner") or {}).get("user"), index=dict(item), job_id=item.get("job_id"))


def merge(primary: RunRef, other: RunRef) -> RunRef:
    """Fill ``primary`` with what ``other`` knows; a live EDH state wins over a recorded one."""
    for name in ("entry_id", "backend", "job_id", "name", "cluster", "namespace", "created_at", "source", "owner",
                 "record", "job", "eks_job", "index"):
        if getattr(primary, name) is None and getattr(other, name) is not None:
            setattr(primary, name, getattr(other, name))
    if other.job is not None or other.eks_job is not None:
        primary.state = other.state or primary.state
    elif primary.state in (None, "submitted", "planned") and other.state:
        primary.state = other.state
    return primary


class Listing:
    """EDH's owner-filtered listings for one command, fetched at most once each."""

    def __init__(self, ctx, settings, client, catalog, hours: int = RESOLVE_HOURS):
        self.ctx, self.settings, self.client, self.catalog = ctx, settings, client, catalog
        self.hours = max(1, min(int(hours), MAX_LIST_HOURS))
        self._batch = None
        self._eks = None

    def batch_jobs(self) -> list:
        if self._batch is None:
            self._batch = batch.own_jobs(self.client, self.hours * 3600)
        return self._batch

    def eks_jobs(self) -> list:
        if self._eks is None:
            module = run.eks_backend()
            self._eks = []
            if module is not None and run.team_block(self.settings, "eks"):
                try:
                    self._eks = [j for j in module.list_jobs(self.client, self.settings) or [] if isinstance(j, Mapping)]
                except batch.EdhNotLoggedIn:
                    raise
                except batch.EdhError:
                    self._eks = []
        return self._eks

    def refs(self) -> list:
        found = [r for r in (ref_from_job(j, self.catalog) for j in self.batch_jobs()) if r is not None]
        found += [r for r in (ref_from_eks(j, self.catalog) for j in self.eks_jobs()) if r is not None]
        return found

    def refs_or_none(self, out=None) -> list:
        """``refs()``, or [] with a warning when EDH cannot be asked (a local record is still shown)."""
        try:
            return self.refs()
        except (batch.EdhError, batch.EdhConfigError) as exc:
            if out is not None:
                out.warn(f"EDH's current state is unknown ({batch._scrub(getattr(exc, 'message', None) or exc)}); "
                         "showing this computer's record")
            self._batch = self._batch if self._batch is not None else []
            self._eks = self._eks if self._eks is not None else []
            return []


def records_reader(ctx, settings, client, catalog, out=None) -> run.RecordsReader | None:
    """The run-records reader: ``edh.runs.recordsBucket``, else the run contract of a deployed definition (cached
    readiness, at most three EDH reads)."""
    uri = run.records_uri(None, settings)
    if not uri:
        try:
            states = run.discover(ctx, settings, client, catalog, out or batch._Out("runs", True), fresh=False)
        except Exception:  # noqa: BLE001 - records are optional
            states = {}
        for per in states.values():
            state = per.get("batch")
            if state is not None and run.records_uri(state, settings):
                uri = run.records_uri(state, settings)
                break
    return run.RecordsReader(settings, uri, getattr(settings, "region", None)) if uri else None


def _index_months(since: datetime, until: datetime) -> list:
    months, current = [], datetime(since.year, since.month, 1, tzinfo=since.tzinfo)
    while current <= until and len(months) < 36:
        months.append(current.strftime("%Y-%m"))
        current = datetime(current.year + (current.month // 12), current.month % 12 + 1, 1, tzinfo=since.tzinfo)
    return months


def index_refs(reader: run.RecordsReader | None, since: datetime, entry_id: str | None = None) -> list:
    """Index objects of the run records since a time (at most ``MAX_INDEX_OBJECTS``)."""
    if reader is None or not reader.bucket:
        return []
    found = []
    for month in reversed(_index_months(since, run._now())):
        prefix = f"index/{month}/{entry_id}/" if entry_id else f"index/{month}/"
        for item in reader.list(prefix, MAX_INDEX_OBJECTS - len(found)):
            key = str(item.get("key") or "")
            relative = key[len(reader.root):] if key.startswith(reader.root) else key
            data = reader.get_json(relative)
            ref = ref_from_index(data) if isinstance(data, Mapping) else None
            if ref is not None:
                found.append(ref)
        if len(found) >= MAX_INDEX_OBJECTS:
            break
    return found


def _index_ref(reader: run.RecordsReader | None, catalog, run_id: str) -> RunRef | None:
    entry_id = entry_of_run_id(run_id, catalog)
    if reader is None or not entry_id:
        return None
    match = _RUN_ID_PARTS.match(run_id)
    if match and match.group("date"):
        months = [f"20{match.group('date')[:2]}-{match.group('date')[2:4]}"]
    else:
        months = list(reversed(_index_months(run._now() - timedelta(days=92), run._now())))
    for month in months:
        data = reader.get_json(f"index/{month}/{entry_id}/{run_id}.json")
        if isinstance(data, Mapping):
            return ref_from_index(data)
    return None


def _newest(refs) -> RunRef | None:
    refs = [r for r in refs if r is not None]
    return max(refs, key=lambda r: r.created_at or datetime.min.replace(tzinfo=run._now().tzinfo)) if refs else None


def resolve_run(ctx, settings, client, catalog, text: str, *, succeeded_only: bool = False,
                listing: Listing | None = None, out=None, cloud_only: bool = False) -> RunRef:
    """The run a RUN reference names (see the module docstring); exit 2 when ambiguous, exit 4 when not found.

    ``cloud_only``: ``@last`` and ``@last:<entry>`` consider Batch and EKS runs only (an input of a cloud run cannot
    read the outputs of a run on this machine)."""
    text = str(text or "").strip()
    listing = listing or Listing(ctx, settings, client, catalog)
    local = {r["run_id"]: ref_from_record(r) for r in run.local_records()}
    if cloud_only and text.startswith("@last"):
        local = {k: v for k, v in local.items() if v.backend != "local"}

    def live(ref: RunRef) -> RunRef:
        """The local record merged with EDH's current state of the same run, else with the run-records index.

        With ``out`` (read-only commands) an unreachable EDH only warns; without it (cancel, rerun) it fails."""
        for other in (listing.refs_or_none(out) if out is not None else listing.refs()):
            if other.run_id == ref.run_id or (ref.job_id and other.job_id == ref.job_id):
                return merge(ref, other)
        if ref.state not in FINAL and ref.backend in ("batch", "eks"):
            records = _records_of(ref, settings)
            reader = run.RecordsReader(settings, records, _region(ref, settings)) if records else None
            indexed = _index_ref(reader, catalog, str(ref.run_id)) if reader is not None else None
            if indexed is not None and indexed.state in FINAL:
                ref.state, ref.index = indexed.state, indexed.index
        return ref

    if text == "@last" or text.startswith("@last:"):
        entry_id = text[6:] or None
        if entry_id:
            catalog.entry(entry_id)
        pool = {r.run_id: r for r in listing.refs()}
        for run_id, ref in local.items():
            pool[run_id] = merge(ref, pool[run_id]) if run_id in pool else ref
        candidates = [r for r in pool.values() if not entry_id or r.entry_id == entry_id]
        if entry_id or succeeded_only:
            candidates = [r for r in candidates if r.state == "succeeded"]
            if not candidates:
                reader = records_reader(ctx, settings, client, catalog)
                user = batch._user(settings, client)
                candidates = [r for r in index_refs(reader, run._now() - timedelta(days=31), entry_id)
                              if r.state == "succeeded" and (r.owner in (None, user))]
        found = _newest(candidates)
        if found is None:
            what = f"succeeded run of {entry_id}" if entry_id else "run"
            raise BatchFailure(EXIT_NOT_FOUND, f"no {what} found (this computer's records and your EDH jobs of the last "
                                               f"{listing.hours // 24} days)",
                               hint="List your runs with: pai edh runs list --since 30d")
        return found
    if _UUID.match(text):
        for ref in listing.refs():
            if ref.job_id == text:
                return merge(local[ref.run_id], ref) if ref.run_id in local else ref
        for ref in local.values():
            if ref.job_id == text:
                return ref
        if any(j.get("jobId") == text for j in listing.batch_jobs()):
            raise BatchFailure(EXIT_NOT_FOUND, f"job {text} is not a catalog run", hint=f"pai edh batch show {text}")
        raise BatchFailure(EXIT_NOT_FOUND, f"job {text} is not among your runs of the last {listing.hours // 24} days",
                           hint="EDH lists only your own jobs.")
    if text.startswith(("/", "./", "~")) or os.path.isdir(os.path.expanduser(text)):
        raise BatchFailure(EXIT_NOT_FOUND, f"{text}: local run folders are not supported by this pai version")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,50}", text):
        raise BatchFailure(EXIT_USAGE, f"{text!r} is not a run id, a job id, @last or @last:<entry>")
    if text in local:
        return live(local[text])
    remote = {r.run_id: r for r in listing.refs()}
    if text in remote:
        return remote[text]
    names = sorted({*local, *remote})
    matches = [n for n in names if n.startswith(text)]
    if len(matches) == 1:
        found = matches[0]
        return live(local[found]) if found in local else remote[found]
    if len(matches) > 1:
        raise BatchFailure(EXIT_USAGE, f"{text} matches several runs: {', '.join(matches[:8])}"
                                       + (" ..." if len(matches) > 8 else ""))
    indexed = _index_ref(records_reader(ctx, settings, client, catalog), catalog, text)
    if indexed is not None:
        return indexed
    raise BatchFailure(EXIT_NOT_FOUND, f"run {text} not found (this computer's records, your EDH jobs of the last "
                                       f"{listing.hours // 24} days, the run-records index)",
                       hint="List your runs with: pai edh runs list --since 30d")


# =============================================================================================================
# Helpers shared by the commands
# =============================================================================================================

def _hours(since_s: int) -> int:
    return max(1, int(math.ceil(since_s / 3600)))


def _since(text: str) -> int:
    seconds = run.duration_s(text, "--since", "h")
    if seconds <= 0 or seconds > MAX_LIST_HOURS * 3600:
        raise BatchFailure(EXIT_USAGE, f"--since must be between 1h and {MAX_LIST_HOURS // 24}d")
    return seconds


def _state_of(states_cache: Mapping | None, ref: RunRef):
    per = (states_cache or {}).get(ref.entry_id) or {}
    return per.get(ref.backend or "batch")


def _outputs_uri(ref: RunRef, settings, state=None) -> str | None:
    uri = ((ref.record or {}).get("outputs") or {}).get("uri") or (ref.index or {}).get("outputs_uri")
    if uri:
        return str(uri)
    bucket = (run.outputs_bucket(state, settings) if state is not None else None) or \
        run.team_block(settings, "runs").get("outputs_bucket")
    if not bucket and ref.job:
        contract = run._contract_of(_job_env(ref.job))
        bucket = ((contract or {}).get("outputs") or {}).get("bucket")
    return f"s3://{bucket}/{run.OUTPUTS_ROOT}{ref.entry_id}/{ref.run_id}/" if bucket and ref.entry_id else None


def _records_of(ref: RunRef, settings, state=None) -> str | None:
    if ref.record and (ref.record.get("outputs") or {}).get("records_uri"):
        return str(ref.record["outputs"]["records_uri"])
    if ref.job:
        contract = run._contract_of(_job_env(ref.job))
        if contract and contract.get("records"):
            return str(contract["records"]).rstrip("/")
    return run.records_uri(state, settings)


def _session_client(settings, name: str, region: str | None):
    session = run.aws_session(settings, region)
    return session.client(name, region_name=region) if session is not None else None


def _region(ref: RunRef, settings) -> str | None:
    if ref.job:
        region = batch._arn_region(ref.job.get("jobArn")) or batch._arn_region(ref.job.get("jobDefinition"))
        if region:
            return region
    arn = ((ref.record or {}).get("backend") or {}).get("definition_arn")
    return batch._arn_region(arn) or getattr(settings, "region", None)


def _glob_regex(pattern: str) -> re.Pattern:
    """A glob over relative keys: ``**`` spans folders, ``*`` and ``?`` stay inside one."""
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        elif pattern[i] == "[":
            end = pattern.find("]", i)
            if end == -1:
                out.append(re.escape(pattern[i]))
                i += 1
            else:
                out.append(pattern[i:end + 1])
                i = end + 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("^" + "".join(out) + "$")


def classify(entry, relative: str) -> list:
    """The declared artifacts (names and kinds) a key under the run prefix belongs to."""
    found = []
    for item in (entry.outputs.get("artifacts") if entry else None) or []:
        if item.get("glob") and _glob_regex(str(item["glob"])).match(relative):
            found.append({"name": item.get("name"), "kind": item.get("kind")})
    return found


# =============================================================================================================
# Commands
# =============================================================================================================

@click.group("runs")
def runs_group():
    """Your catalog runs: list, show, watch, logs, artifacts, cancel, rerun and keep.

    \b
    RUN: a run id (or a unique prefix), a Batch job id, an EKS job name, @last, or @last:<entry>.
      pai edh runs list
      pai edh runs show @last
      pai edh runs logs @last --follow
      pai edh runs rerun @last --set max_iterations=200
    """


@runs_group.command("list")
@click.option("--since", "since_text", default="7d", show_default=True, metavar="DURATION",
              help="Runs created within this window.")
@click.option("--status", type=click.Choice(STATES), help="Only runs in this state.")
@click.option("--entry", "entry_id", metavar="ID", help="Only runs of this catalog entry.")
@click.option("--team", is_flag=True, help="Everyone's runs from the run-records index (needs read access).")
@click.option("--source", type=click.Choice(SOURCES), help="Only runs started this way.")
@_json_option
@click.pass_context
def list_cmd(ctx, since_text, status, entry_id, team, source, as_json):
    """List your runs (with --team: the team's), newest first."""

    def body(out, settings, client):
        catalog = run.load_catalog(run._obj(ctx), settings)
        if entry_id:
            catalog.entry(entry_id)
        since_s = _since(since_text)
        since = run._now() - timedelta(seconds=since_s)
        refs: dict = {}
        for record in run.local_records():
            ref = ref_from_record(record)
            if ref.created_at and ref.created_at >= since:
                refs[ref.run_id] = ref
        listing = Listing(ctx, settings, client, catalog, _hours(since_s))
        for ref in listing.refs():
            refs[ref.run_id] = merge(refs[ref.run_id], ref) if ref.run_id in refs else ref
        reader = records_reader(ctx, settings, client, catalog, out)
        indexed = index_refs(reader, since, entry_id) if reader is not None else []
        user = batch._user(settings, client)
        for ref in indexed:
            if not team and ref.owner not in (None, user):
                continue
            refs[ref.run_id] = merge(refs[ref.run_id], ref) if ref.run_id in refs else ref
        missing = []
        if reader is None or reader.client() is None or reader.denied:
            missing = ["result", "runs older than EDH's listing"] + (["the team's runs"] if team else [])
            out.warn(f"{_DENIED} Missing: {', '.join(missing)}.")
        rows = []
        for ref in refs.values():
            if entry_id and ref.entry_id != entry_id:
                continue
            if status and ref.state != status:
                continue
            if source and ref.source != source:
                continue
            if not team and ref.owner not in (None, user):
                continue
            row = ref.view(settings)
            row["result"] = (ref.index or {}).get("result")
            row["runtime_s"] = (ref.index or {}).get("runtime_s")
            if ref.job and row["runtime_s"] is None:
                row["runtime_s"] = batch.job_view(ref.job)["duration_seconds"]
            rows.append(row)
        rows.sort(key=lambda r: r["created_at"] or "", reverse=True)
        if not rows:
            out.info(f"No runs created in the last {run.human_duration(since_s)}.")

        def human(d):
            columns = [("run_id", "RUN"), ("entry", "ENTRY"), ("state", "STATE"), ("backend", "BACKEND"),
                       ("source", "SOURCE"), ("created_at", "CREATED"), ("runtime", "RUNTIME"), ("result", "RESULT")]
            if team:
                columns.insert(5, ("owner", "OWNER"))
            batch._table([dict(r, runtime=run.human_duration(r["runtime_s"]) if r["runtime_s"] is not None else "")
                          for r in d["runs"]], columns)

        return {"runs": rows, "since_seconds": since_s, "team": team, "missing": missing}, human

    batch._run(ctx, "runs.list", as_json, body)


def _local_artifacts(ref: RunRef, entry) -> tuple:
    """``(files, readable)`` of a local run: ``<run dir>/outputs/<n>/...``, matched against the declared artifacts
    relative to each collected folder (the same layout the run would have uploaded)."""
    folder = local_dir(ref.record)
    root = folder / "outputs" if folder else None
    if root is None or not root.is_dir():
        return [], False
    found = []
    for path in sorted(p for p in root.rglob("*") if p.is_file() and not p.is_symlink()):
        inner = path.relative_to(root)
        relative = "/".join(inner.parts[1:]) if len(inner.parts) > 1 else inner.as_posix()
        found.append({"key": str(path), "relative": relative, "size": path.stat().st_size, "last_modified": None,
                      "artifacts": classify(entry, relative)})
        if len(found) >= 1000:
            break
    return found, True


def _artifact_listing(ref: RunRef, settings, entry, uri: str | None, region: str | None) -> tuple:
    """``(objects, readable)`` under the run's outputs prefix, with their artifact names."""
    if ref.backend == "local":
        return _local_artifacts(ref, entry)
    parts = run.split_s3(uri) if uri else None
    if not parts:
        return [], False
    s3 = _session_client(settings, "s3", region)
    if s3 is None:
        return [], False
    reader = run.RecordsReader(settings, None)
    objects = run.list_objects(s3, parts[0], parts[1], 1000, reader)
    if reader.denied:
        return [], False
    found = []
    for item in objects:
        relative = str(item["key"])[len(parts[1]):]
        found.append({**item, "relative": relative, "artifacts": classify(entry, relative)})
    return found, True


@runs_group.command("show")
@click.argument("run_ref", metavar="RUN")
@_json_option
@click.pass_context
def show_cmd(ctx, run_ref, as_json):
    """Show one run: state, settings, inputs, result, outputs (with their expiry), logs and the next step."""

    def body(out, settings, client):
        catalog = run.load_catalog(run._obj(ctx), settings)
        ref = resolve_run(ctx, settings, client, catalog, run_ref, out=out)
        entry = catalog.entries.get(ref.entry_id)
        view = ref.view(settings)
        record = ref.record or {}
        view["settings"] = record.get("settings") or ({k: _job_env(ref.job).get(s["env"]) for k, s in
                                                      entry.settings.items() if s.get("env") in _job_env(ref.job)}
                                                     if ref.job and entry else {})
        view["inputs"] = record.get("inputs") or {}
        view["parents"] = record.get("parents") or []
        view["rerun_of"] = record.get("rerun_of")
        if ref.job:
            job = batch.job_view(ref.job)
            view["job"] = {k: job[k] for k in ("status", "status_reason", "started_at", "stopped_at",
                                               "duration_seconds", "attempts", "log_group", "log_stream", "queue",
                                               "definition", "timeout_seconds")}
            if ref.state == "failed":
                view["kind"] = batch.failure_kind(ref.job)
        if ref.eks_job:
            view["eks"] = {k: ref.eks_job.get(k) for k in ("state", "reason", "cluster", "namespace", "uid",
                                                           "created_at", "started_at", "completed_at")}
            if ref.state == "failed" and "DeadlineExceeded" in str(ref.eks_job.get("reason") or ""):
                view["kind"] = "deadline"
        if ref.backend == "local":
            folder = local_dir(record)
            uri = f"file://{folder}/outputs/" if folder else None
            records, reader, status = None, None, local_status(record)
            view["log_file"] = str(folder / "logs" / "container.log") if folder else None
        else:
            uri = _outputs_uri(ref, settings)
            records = _records_of(ref, settings)
            reader = run.RecordsReader(settings, records, _region(ref, settings)) if records else None
            status = reader.get_json(f"runs/{ref.entry_id}/{ref.run_id}/status.json") if reader else None
        view["outputs"]["uri"] = uri
        view["records_uri"] = records
        if isinstance(status, Mapping):
            view["status"] = {k: status.get(k) for k in ("state", "exit_code", "reason", "kind", "attempt", "timings",
                                                         "result", "metrics")}
            view["result"] = status.get("result")
            if status.get("state") in FINAL and ref.state not in FINAL:
                view["state"] = status["state"]
        artifacts, readable = _artifact_listing(ref, settings, entry, uri, _region(ref, settings))
        view["artifacts"] = [{"key": a["relative"], "size": a["size"], "artifacts": a["artifacts"]}
                             for a in artifacts if a["artifacts"]][:100]
        view["artifacts_readable"] = readable
        if ref.backend == "local":
            view["outputs"]["expires_on"] = None  # on this machine; nothing expires
        elif not readable and (reader is None or reader.client() is None or reader.denied):
            out.warn(_DENIED)
        price = record.get("price") or {}
        runtime = (view.get("job") or {}).get("duration_seconds")
        if price.get("hourly") and runtime is not None:
            view["cost_estimate"] = round((runtime + (entry.startup_s if entry else 0)) / 3600 * price["hourly"], 2)
        view["next"] = run.next_commands(entry, ref.run_id, view["settings"] or {}) if (
            entry and view["state"] == "succeeded") else []

        def human(v):
            for key in ("run_id", "entry", "state", "backend", "source", "owner", "label", "preset", "created_at",
                        "job_id", "k8s_job"):
                if v.get(key) not in (None, ""):
                    click.echo(f"{key.replace('_', ' '):<14}{v[key]}")
            job = v.get("job") or {}
            if job.get("status_reason"):
                click.echo(f"{'reason':<14}{job['status_reason']}")
            if v.get("kind"):
                click.echo(f"{'kind':<14}{v['kind']}")
            if job.get("duration_seconds") is not None:
                click.echo(f"{'runtime':<14}{run.human_duration(job['duration_seconds'])}")
            if v["settings"]:
                click.echo(f"{'settings':<14}" + " ".join(f"{k}={x}" for k, x in v["settings"].items()))
            for name, item in (v["inputs"] or {}).items():
                click.echo(f"{'input':<14}{name} {item.get('uri')}" + (f" (run {item['from_run']})"
                                                                     if item.get("from_run") else ""))
            if v.get("result"):
                click.echo(f"{'result':<14}{v['result']}")
            if v["outputs"].get("uri"):
                expiry = f"  (expires {v['outputs']['expires_on']})" if v["outputs"].get("expires_on") else ""
                click.echo(f"{'outputs':<14}{v['outputs']['uri']}{expiry}")
            for item in v["artifacts"][:20]:
                names = ", ".join(a["name"] for a in item["artifacts"] if a.get("name"))
                click.echo(f"{'artifact':<14}{item['key']}  {item['size']} bytes  [{names}]")
            if job.get("log_stream"):
                click.echo(f"{'log':<14}{job['log_group']} {job['log_stream']}")
            if v.get("log_file"):
                click.echo(f"{'log':<14}{v['log_file']}")
            if v.get("cost_estimate") is not None:
                click.echo(f"{'cost':<14}~{run.money(v['cost_estimate'])} (estimate)")
            for command in v["next"]:
                click.echo(f"{'next':<14}{command}")

        return view, human

    batch._run(ctx, "runs.show", as_json, body)


def target_from_ref(ref: RunRef, catalog, settings) -> run.WatchTarget:
    entry = catalog.entries.get(ref.entry_id)
    record = ref.record or {}
    contract_v1 = ((record.get("image") or {}).get("contract") == "v1") or bool(
        ref.job and run._contract_of(_job_env(ref.job)))
    return run.WatchTarget(run_id=ref.run_id, entry=entry, backend=ref.backend or "batch", job_id=ref.job_id,
                           name=ref.name, cluster=ref.cluster, namespace=ref.namespace,
                           created=ref.created_at, records=_records_of(ref, settings) if contract_v1 else None,
                           outputs_uri=_outputs_uri(ref, settings), hourly=(record.get("price") or {}).get("hourly"),
                           startup_s=entry.startup_s if entry else 0, since=run._monotonic())


@runs_group.command("watch")
@click.argument("run_refs", metavar="RUN...", nargs=-1, required=True)
@click.option("--watch-timeout", metavar="DURATION", help="Stop watching after this long (exit 6; the runs continue).")
@_json_option
@click.pass_context
def watch_cmd(ctx, run_refs, watch_timeout, as_json):
    """Follow runs to their end; the exit code is the outcome (Ctrl-C stops watching only)."""

    def body(out, settings, client):
        catalog = run.load_catalog(run._obj(ctx), settings)
        listing = Listing(ctx, settings, client, catalog)
        targets, ended = [], []
        for text in run_refs:
            ref = resolve_run(ctx, settings, client, catalog, text, listing=listing, out=out)
            if ref.job is None and ref.eks_job is None and ref.state in FINAL:
                ended.append(ref)  # gone from EDH's listing; its record or index says how it ended
                continue
            if ref.backend == "batch" and not ref.job_id:
                raise BatchFailure(EXIT_NOT_FOUND, f"run {ref.run_id} has no Batch job id; it was never submitted")
            targets.append(target_from_ref(ref, catalog, settings))
        for ref in ended:
            out.info(f"{ref.run_id} already ended: {ref.state}")
        timeout_s = run.duration_s(watch_timeout, "--watch-timeout") if watch_timeout else None
        views = [dict(ref.view(settings), final=True) for ref in ended]
        failed = [r for r in ended if r.state != "succeeded"]
        if targets:
            try:
                result = run.watch_runs(ctx, out, settings, client, targets, timeout_s)
            except BatchFailure as failure:
                if views and isinstance(failure.data, dict):
                    failure.data = {"runs": views + list(failure.data.get("runs") or [failure.data])}
                raise
            views += list(result.get("runs") or [result]) if isinstance(result, dict) else []
        data = {"runs": views} if len(views) != 1 else views[0]
        if failed:
            raise BatchFailure(EXIT_RUN_FAILED, f"run {failed[0].run_id} {failed[0].state}", kind=failed[0].state,
                               data=data, hint=f"Details: pai edh runs show {failed[0].run_id}")
        return data, None

    batch._run(ctx, "runs.watch", as_json, body)


def _record_log_lines(reader: run.RecordsReader, ref: RunRef, seen: set) -> list:
    lines, total = [], 0
    for item in sorted(reader.list(f"logs/{ref.entry_id}/{ref.run_id}/"), key=lambda i: str(i["key"])):
        key = str(item["key"])
        if key in seen or total > MAX_LOG_BYTES:
            continue
        data = reader.get_bytes(key[len(reader.root):], MAX_LOG_BYTES - total)
        if data is None:
            continue
        seen.add(key)
        total += len(data)
        lines.extend(data.decode("utf-8", errors="replace").splitlines())
    return lines


def _local_logs(out, ref: RunRef, tail: int | None):
    """The container log of a local run (``<run dir>/logs/container.log``, written redacted)."""
    folder = local_dir(ref.record)
    path = folder / "logs" / "container.log" if folder else None
    if path is None or not path.is_file() or path.is_symlink():
        raise BatchFailure(EXIT_NOT_FOUND, f"local run {ref.run_id} has no log file on this machine")
    with open(path, "rb") as handle:
        handle.seek(max(0, path.stat().st_size - MAX_LOG_BYTES))
        lines = handle.read(MAX_LOG_BYTES).decode("utf-8", errors="replace").splitlines()
    lines = [batch._scrub(line) for line in (lines[-tail:] if tail else lines)]
    data = {"run_id": ref.run_id, "state": ref.state, "source": "local", "log_file": str(path),
            "lines": lines if out.as_json else []}

    def human(d):
        for line in lines:
            click.echo(line)

    return data, human


@runs_group.command("logs")
@click.argument("run_ref", metavar="RUN")
@click.option("--follow", is_flag=True, help="Keep printing new lines until the run ends (exit 10 if it failed).")
@click.option("--tail", type=click.IntRange(1, 100000), metavar="N", help="Only the last N lines.")
@click.option("--source", "log_source", type=click.Choice(["auto", "cloudwatch", "records"]), default="auto",
              show_default=True, help="CloudWatch (your AWS identity) or the run records (also the desktop read "
                                      "grant).")
@click.option("--print-link", is_flag=True, help="Only print where to read the logs.")
@_json_option
@click.pass_context
def logs_cmd(ctx, run_ref, follow, tail, log_source, print_link, as_json):
    """Print a run's logs: CloudWatch with your AWS credentials, else the run records' log parts."""

    def body(out, settings, client):
        catalog = run.load_catalog(run._obj(ctx), settings)
        ref = resolve_run(ctx, settings, client, catalog, run_ref, out=out)
        if ref.backend == "local":
            return _local_logs(out, ref, tail)
        region = _region(ref, settings)
        view = batch.job_view(ref.job) if ref.job else {}
        group = view.get("log_group") or batch._batch_setting(settings, "log_group") or batch.DEFAULT_LOG_GROUP
        stream = view.get("log_stream")
        console = batch._console_url(region, group, stream) if region and ref.backend == "batch" else None
        data = {"run_id": ref.run_id, "state": ref.state, "log_group": group if ref.backend == "batch" else None,
                "log_stream": stream, "console_url": console, "source": None, "lines": []}
        if print_link:
            steps = batch._portal_steps(settings, client, view or {"log_group": group}, console)
            data["how_to_view"] = steps
            return data, lambda d: [click.echo(f"{i}. {s}") for i, s in enumerate(d["how_to_view"], 1)]
        records = _records_of(ref, settings)
        reader = run.RecordsReader(settings, records, region) if records else None
        logs_client = None
        if log_source in ("auto", "cloudwatch") and ref.backend == "batch":
            logs_client = _session_client(settings, "logs", region) if region else None
            if logs_client is None and log_source == "cloudwatch":
                raise BatchFailure(EXIT_AUTH, "no AWS credentials found, so the CLI cannot read CloudWatch Logs",
                                   hint=f"Your AWS identity needs logs:GetLogEvents on {group}, or use --source records.")
        use_records = logs_client is None and reader is not None and reader.client() is not None
        if logs_client is None and not use_records:
            out.warn(_DENIED)
            if ref.backend == "eks":
                steps = [f"With your own AWS identity: pai edh eks logs {ref.name or ref.run_id} (the namespace's "
                         "CloudWatch log group).",
                         "Or read the run records with the desktop read grant: pai edh runs logs "
                         f"{ref.run_id} --source records (one-time setup step OP-I3)."]
            else:
                steps = batch._portal_steps(settings, client, view or {"log_group": group}, console)
            data["how_to_view"] = steps
            return data, lambda d: [click.echo(f"{i}. {s}") for i, s in enumerate(d["how_to_view"], 1)]
        data["source"] = "cloudwatch" if logs_client is not None else "records"

        def emit(lines):
            for line in lines:
                text = batch._scrub(str(line).rstrip("\n"))
                if out.as_json and follow:
                    out.emit_line({"run_id": ref.run_id, "line": text})
                elif out.as_json:
                    data["lines"].append(text)
                else:
                    click.echo(text)

        seen: set = set()
        token = None
        state = ref.state
        last_check = run._monotonic()
        try:
            first = True
            while True:
                if logs_client is not None:
                    try:
                        if not stream:
                            events = []
                        elif first and tail and not follow:
                            events = batch._tail_events(logs_client, group, stream, min(tail, 10000))
                        else:
                            events, token = batch._read_events(logs_client, group, stream, token)
                    except BatchFailure as err:
                        # Batch names the stream before the container starts; CloudWatch creates it with the first
                        # line. Until then there is nothing to read yet, which is not an error.
                        if err.exit_code != EXIT_NOT_FOUND or state in FINAL:
                            raise
                        events = []
                        if first and not follow:
                            out.warn(f"No log lines yet: run {ref.run_id} is {state}; its log stream starts with the "
                                     f"container. Follow it with: pai edh runs logs {ref.run_id} --follow")
                    lines = [e.get("message", "") for e in events]
                else:
                    lines = _record_log_lines(reader, ref, seen)
                if first and tail:
                    lines = lines[-tail:]
                emit(lines)
                first = False
                if not follow or (state in FINAL and not lines):
                    break
                run._sleep(batch.LOG_POLL_SECONDS if logs_client is not None else LOG_POLL_SECONDS)
                if run._monotonic() - last_check >= batch.MIN_WATCH_SECONDS:
                    last_check = run._monotonic()
                    fresh = resolve_run(ctx, settings, client, catalog, ref.run_id)
                    state = fresh.state
                    if fresh.job and not stream:
                        stream = batch.job_view(fresh.job).get("log_stream")
                    if reader is not None and use_records:
                        status = reader.get_json(f"runs/{ref.entry_id}/{ref.run_id}/status.json")
                        if isinstance(status, Mapping) and status.get("state") in FINAL:
                            state = status["state"]
        except KeyboardInterrupt:
            raise BatchFailure(EXIT_INTERRUPTED, "interrupted; nothing was cancelled") from None
        data["state"] = state
        if follow:
            out.streamed = out.as_json
            if state in ("failed", "timed-out", "cancelled", "lost"):
                raise BatchFailure(EXIT_RUN_FAILED, f"run {ref.run_id} {state}", data=data,
                                   kind=batch.failure_kind(ref.job) if ref.job and state == "failed" else state,
                                   hint=f"Details: pai edh runs show {ref.run_id}")
        return data, None

    batch._run(ctx, "runs.logs", as_json, body)


def _safe_target(folder: Path, relative: str) -> Path | None:
    """The download path of a key under the run prefix, or None when it would leave the folder."""
    if not relative or relative.startswith("/") or "\\" in relative:
        return None
    parts = Path(relative).parts
    if any(p in ("..", "") for p in parts):
        return None
    target = (folder / relative).resolve()
    try:
        target.relative_to(folder.resolve())
    except ValueError:
        return None
    return target


@runs_group.command("artifacts")
@click.argument("run_ref", metavar="RUN")
@click.option("--download", "download_dir", type=click.Path(file_okay=False), metavar="DIR",
              help="Download the matching objects into DIR (created if missing).")
@click.option("--include", "include", metavar="GLOB", help="Only keys that match this glob (relative to the run).")
@click.option("--uri", "uri_only", is_flag=True, help="Only print the outputs URI (needs no AWS credentials).")
@_json_option
@click.pass_context
def artifacts_cmd(ctx, run_ref, download_dir, include, uri_only, as_json):
    """List (or download) a run's outputs: s3://<checkpoints-bucket>/edh-runs/<entry>/<run id>/."""

    def body(out, settings, client):
        catalog = run.load_catalog(run._obj(ctx), settings)
        ref = resolve_run(ctx, settings, client, catalog, run_ref, out=out)
        entry = catalog.entries.get(ref.entry_id)
        local = ref.backend == "local"
        folder = local_dir(ref.record) if local else None
        uri = (f"file://{folder}/outputs/" if folder else None) if local else _outputs_uri(ref, settings)
        if uri is None:
            raise BatchFailure(EXIT_NOT_FOUND, f"the outputs location of {ref.run_id} is unknown",
                               hint="Set edh.runs.outputsBucket (pai edh init --refresh writes it).")
        data = {"run_id": ref.run_id, "uri": uri,
                "expires_on": None if local else ref.view(settings)["outputs"]["expires_on"],
                "objects": [], "downloaded": []}
        if uri_only:
            return data, lambda d: click.echo(d["uri"])
        objects, readable = _artifact_listing(ref, settings, entry, uri, _region(ref, settings))
        if not readable:
            if local:
                raise BatchFailure(EXIT_NOT_FOUND, f"local run {ref.run_id} has no outputs folder on this machine")
            raise BatchFailure(EXIT_AUTH, _DENIED, hint=f"The outputs: {uri} (`--uri` prints it).")
        pattern = _glob_regex(include) if include else None
        chosen = [o for o in objects if pattern is None or pattern.match(o["relative"])]
        data["objects"] = [{"key": o["relative"], "size": o["size"], "last_modified": o["last_modified"],
                            "artifacts": o["artifacts"]} for o in chosen]
        if download_dir and local:
            raise BatchFailure(EXIT_USAGE, f"the outputs of local run {ref.run_id} are already on this machine: {uri}")
        if download_dir:
            folder = Path(download_dir).expanduser()
            folder.mkdir(parents=True, exist_ok=True)
            s3 = _session_client(settings, "s3", _region(ref, settings))
            bucket = run.split_s3(uri)[0]
            for item in chosen:
                target = _safe_target(folder, item["relative"])
                if target is None:
                    out.warn(f"skipped {item['relative']!r}: it would be written outside {folder}")
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                s3.download_file(bucket, item["key"], str(target))
                data["downloaded"].append(str(target))

        def human(d):
            batch._table([dict(o, artifact=", ".join(a["name"] for a in o["artifacts"] if a.get("name")))
                          for o in d["objects"]],
                         [("key", "KEY"), ("size", "BYTES"), ("last_modified", "MODIFIED"), ("artifact", "ARTIFACT")])
            out.info(f"{d['uri']}" + (f" (expires {d['expires_on']})" if d["expires_on"] else ""))
            if d["downloaded"]:
                out.info(f"Downloaded {len(d['downloaded'])} objects into {download_dir}.")

        return data, human

    batch._run(ctx, "runs.artifacts", as_json, body)


@runs_group.command("cancel")
@click.argument("run_ref", metavar="RUN")
@click.option("--reason", default=None, help="Reason recorded on the job.")
@click.option("--yes", is_flag=True, help="Do not ask for confirmation.")
@_json_option
@click.pass_context
def cancel_cmd(ctx, run_ref, reason, yes, as_json):
    """Cancel one of your runs (only a job in your own EDH listing; EDH checks the owner again)."""

    def body(out, settings, client):
        catalog = run.load_catalog(run._obj(ctx), settings)
        ref = resolve_run(ctx, settings, client, catalog, run_ref)
        data = {"run_id": ref.run_id, "backend": ref.backend, "previous_state": ref.state, "cancelled": False}
        if ref.state in FINAL:
            out.info(f"Run {ref.run_id} already {ref.state}; nothing to cancel.")
            return data, None
        if ref.backend == "local":
            raise BatchFailure(EXIT_USAGE, f"local run {ref.run_id} runs in the foreground of the terminal that "
                                           "started it: stop it there with Ctrl-C")
        if ref.backend == "batch":
            if ref.job is None:  # never act on a job that is not in the caller's own listing
                raise BatchFailure(EXIT_NOT_FOUND, f"run {ref.run_id} is not among your current EDH jobs",
                                   hint="EDH lists only your own jobs; an old run cannot be cancelled any more.")
            out.info(f"Run {ref.run_id} (job {ref.job_id}) is {ref.state}.")
            batch._confirm(out, yes, "Cancel this run?")
            batch.cancel_job(client, ref.job_id, batch.cancel_reason(reason, batch._user(settings, client)))
        elif ref.backend == "eks":
            module = run.eks_backend()
            if module is None or ref.eks_job is None:
                raise BatchFailure(EXIT_NOT_FOUND, f"run {ref.run_id} is not among your current EKS jobs")
            out.info(f"Run {ref.run_id} on {ref.cluster} is {ref.state}.")
            batch._confirm(out, yes, "Cancel this run?")
            module.cancel_job(client, settings, cluster=ref.cluster, namespace=ref.namespace, name=ref.name)
        else:
            raise BatchFailure(EXIT_NOT_FOUND, f"run {ref.run_id} has no job to cancel")
        data["cancelled"] = True
        record = run.read_record(ref.run_id)
        if record is not None:
            record["state"] = "cancelled"
            run.write_record(record)
        return data, lambda d: out.info(f"Cancelled {d['run_id']}.")

    batch._run(ctx, "runs.cancel", as_json, body)


def _recorded_env(record: Mapping) -> list:
    try:
        return json.loads(((record.get("request") or {}).get("envVars")) or "[]")
    except ValueError:
        return []


@runs_group.command("rerun")
@click.argument("run_ref", metavar="RUN")
@click.option("--set", "sets", multiple=True, metavar="KEY=VALUE", help="Change a setting (repeatable).")
@click.option("--latest", is_flag=True, help="Use the entry's current definition when the recorded revision is gone.")
@click.option("--backend", type=click.Choice(["batch", "eks"]), help="Run it on another backend.")
@click.option("--dry-run", is_flag=True, help="Print the exact request; submit nothing.")
@click.option("--watch", is_flag=True, help="Follow the run to its end; the exit code is the outcome.")
@click.option("--watch-timeout", metavar="DURATION", help="Stop watching after this long (exit 6).")
@click.option("--yes", is_flag=True, help="Do not ask for confirmation.")
@_json_option
@click.pass_context
def rerun_cmd(ctx, run_ref, sets, latest, backend, dry_run, watch, watch_timeout, yes, as_json, **local_kwargs):
    """Run a recorded run again: the same request, apart from the run id (and what --set changes)."""

    def body(out, settings, client):
        catalog = run.load_catalog(run._obj(ctx), settings)
        ref = resolve_run(ctx, settings, client, catalog, run_ref)
        entry = catalog.entry(ref.entry_id)
        record = ref.record or {}
        recorded = record.get("request") or {}
        timeout_s = run.duration_s(watch_timeout, "--watch-timeout") if watch_timeout else None
        to_local = bool(local_kwargs.get("local")) or (ref.backend == "local" and backend is None)
        if to_local:
            if backend is not None:
                raise BatchFailure(EXIT_USAGE, f"--local and --backend {backend} contradict each other")
            return _rerun_locally(ctx, entry, ref, sets, dry_run, yes, as_json, local_kwargs)
        same_backend = backend in (None, ref.backend)
        if recorded and ref.backend == "batch" and same_backend and not latest:
            name = ((record.get("backend") or {}).get("definition_arn") or "").rsplit("/", 1)[-1].split(":")[0]
            active = [d for d in batch.visible_definitions(client, name)
                      if d.get("jobDefinitionArn") == recorded.get("job_definition")]
            if not active:
                revision = (record.get("backend") or {}).get("revision")
                newest = max((d.get("revision") for d in batch.visible_definitions(client, name)
                              if isinstance(d.get("revision"), int)), default=None)
                replaced = f" (replaced by {newest})" if newest else ""
                raise BatchFailure(EXIT_CONFLICT, f"revision {revision} of {name} is INACTIVE{replaced}: pai edh runs "
                                                  f"rerun {ref.run_id} --latest")
            return _replay(ctx, out, settings, client, catalog, entry, ref, sets, dry_run, yes, watch, timeout_s)
        # Rebuild the request from what the run recorded (portal runs, another backend, --latest).
        values = dict(record.get("settings") or {})
        if not values and ref.job:
            env = _job_env(ref.job)
            values = {k: env[s["env"]] for k, s in entry.settings.items() if s.get("env") in env}
        inputs = {k: v.get("uri") for k, v in (record.get("inputs") or {}).items() if v.get("uri")}
        if not inputs and ref.job:
            env = _job_env(ref.job)
            for key, spec in entry.inputs.items():
                if spec.get("format") == "bucket-prefix" and env.get(spec.get("env_bucket")):
                    inputs[key] = f"s3://{env[spec['env_bucket']]}/{env.get(spec.get('env_prefix'), '')}"
                elif spec.get("env") in env:
                    inputs[key] = env[spec["env"]]
        local_inputs = [k for k, v in inputs.items() if str(v).startswith("file://")]
        if local_inputs:
            raise BatchFailure(EXIT_USAGE, f"run {ref.run_id} read {', '.join(local_inputs)} from a folder on this "
                                           "machine, which a cloud run cannot: rerun it with --local, or pass the "
                                           "input as an S3 URI with pai edh run")
        changed, _ = run.parse_sets(entry, sets)
        request = run.RunRequest(
            preset=record.get("preset") if record.get("preset") in entry.presets else None,
            sets=tuple(f"{k}={v}" for k, v in {**values, **changed}.items()), inputs=inputs,
            backend=backend or ref.backend or "auto",
            max_runtime=str((record.get("limits") or {}).get("max_runtime_s") or "") or None, allow_long=True,
            label=record.get("label"), rerun_of=ref.run_id, dry_run=dry_run)
        plan = run.plan_run(ctx, out, settings, client, catalog, entry, request, interactive=run._interactive(out))
        if latest and record.get("image"):
            before, after = (record.get("image") or {}).get("uri"), plan.state.detail.get("image")
            if before != after:
                out.info(f"image     {run.short_image(before)} -> {run.short_image(after)} (--latest)")
            if (record.get("entry") or {}).get("digest") != entry.digest12:
                out.info(f"entry     {(record.get('entry') or {}).get('version')} -> v{entry.version} (--latest)")
        return run.execute_plan(ctx, out, settings, client, plan, dry_run=dry_run, plan_out=None, yes=yes,
                                watch=watch, timeout_s=timeout_s)

    batch._run(ctx, "runs.rerun", as_json, body)


def _rerun_locally(ctx, entry, ref: RunRef, sets, dry_run: bool, yes: bool, as_json: bool, local_kwargs: Mapping):
    """``runs rerun --local`` (or a rerun of a local run): the recorded settings and inputs on this machine."""
    module = run.local_module()
    if module is None:
        raise BatchFailure(EXIT_USAGE, "local runs are not available in this pai installation")
    record = ref.record or {}
    values = dict(record.get("settings") or {})
    if not values and ref.job:
        env = _job_env(ref.job)
        values = {k: env[s["env"]] for k, s in entry.settings.items() if s.get("env") in env}
    changed, changed_inputs = run.parse_sets(entry, sets)
    inputs = {}
    for key, item in (record.get("inputs") or {}).items():
        uri = str((item or {}).get("uri") or "")
        inputs[key] = uri[len("file://"):] if uri.startswith("file://") else uri
    inputs.update(changed_inputs)
    options = module.options_from(gpus=local_kwargs.get("gpus"), mount_source=local_kwargs.get("mount_source"),
                                  aws_profile=local_kwargs.get("aws_profile"), out_dir=local_kwargs.get("out_dir"),
                                  runtime_choice=local_kwargs.get("runtime_choice"),
                                  limit_resources=local_kwargs.get("limit_resources"),
                                  env_names=tuple(local_kwargs.get("pass_env") or ()))
    module.run_entry_locally(
        ctx, entry.id, preset=record.get("preset") if record.get("preset") in entry.presets else None,
        flag_values={}, set_pairs=tuple(f"{k}={v}" for k, v in {**values, **changed}.items()),
        inputs={k: v for k, v in inputs.items() if v}, max_runtime=(record.get("limits") or {}).get("max_runtime_s"),
        allow_long=True, label=record.get("label"), options=options, dry_run=dry_run, yes=yes, as_json=as_json,
        command="runs.rerun")


def _replay(ctx, out, settings, client, catalog, entry, ref: RunRef, sets, dry_run, yes, watch, timeout_s):
    """Post the recorded form again under a new run id (``--set`` re-renders the named settings)."""
    record = ref.record
    run_id = run.new_run_id(entry.id, run._taken_run_ids())
    form, new_record = run._renamed(record["request"], record, run_id, settings, client, rerun_of=ref.run_id)
    changed, changed_inputs = run.parse_sets(entry, sets)
    if changed_inputs:
        raise BatchFailure(EXIT_USAGE, "an exact rerun keeps its inputs; rerun with --latest to bind other inputs")
    if changed:
        values = dict(new_record.get("settings") or {})
        updates = {}
        for key, raw in changed.items():
            spec = entry.settings[key]
            values[key] = run.render_value(spec, raw, f"--set {key}")
            updates[str(spec["env"])] = values[key]
        run.check_rules(entry, values, entry.gpus)
        env = run.replace_env(json.loads(form["envVars"]), updates)
        form["envVars"] = json.dumps(env, separators=(",", ":"))
        new_record["settings"] = values
        new_record["request"] = form
    env = json.loads(form["envVars"])
    if len(form["envVars"].encode()) > run.ENV_BUDGET_BYTES:
        raise BatchFailure(EXIT_USAGE, "the run's environment is above the 4096-byte budget")
    state = run.BackendState("batch", "ready", detail={
        "definition": ((record.get("backend") or {}).get("definition_arn") or "").rsplit("/", 1)[-1].split(":")[0],
        "revision": (record.get("backend") or {}).get("revision"),
        "definition_arn": form.get("job_definition"), "queue": form.get("job_queue"),
        "image": (record.get("image") or {}).get("uri"), "contract": (record.get("image") or {}).get("contract"),
        "outputs_bucket": (run.split_s3((record.get("outputs") or {}).get("uri")) or (None,))[0],
        "records": (record.get("outputs") or {}).get("records_uri")})
    plan = run.Plan(entry=entry, run_id=run_id, backend="batch", state=state, preset=str(record.get("preset") or ""),
                    values=dict(new_record.get("settings") or {}), inputs={}, max_runtime_s=int(form["execution_timeout"]),
                    attempts=int((record.get("limits") or {}).get("attempts") or 1), env=env, form=form,
                    dependencies=[], parents=list(record.get("parents") or []),
                    price=dict(record.get("price") or {}), label=record.get("label"), created_at=run._now(),
                    rerun_of=ref.run_id)
    out.info(f"rerun     {ref.run_id} -> {run_id} (the recorded request; revision "
             f"{state.detail.get('revision')} is still ACTIVE)")
    if changed:
        out.info("changed   " + " ".join(f"{entry.settings[k]['env']}={new_record['settings'][k]}" for k in changed))
    if dry_run:
        return new_record, lambda d: click.echo(json.dumps({"method": "POST", "path": f"{batch.API}/job",
                                                            "form": d["request"]}, indent=2))
    batch._confirm(out, yes, "Submit this rerun?")
    result = run.submit(ctx, out, settings, client, plan, new_record)
    if not watch:
        def human(d):
            click.echo(d["run_id"])
            out.info(f"Submitted. Follow it with: pai edh runs watch {d['run_id']}")

        return result, human
    target = run.target_from_plan(plan, settings, result)
    target.records = state.detail.get("records") if state.detail.get("contract") == "v1" else None
    target.outputs_uri = (new_record.get("outputs") or {}).get("uri")
    return run.follow_submitted(ctx, out, settings, client, result, target, timeout_s)


@runs_group.command("keep")
@click.argument("run_ref", metavar="RUN")
@click.option("--all", "copy_all", is_flag=True, help="Copy every object, intermediate checkpoints included.")
@_json_option
@click.pass_context
def keep_cmd(ctx, run_ref, copy_all, as_json):
    """Copy a run's outputs into the versioned models bucket, so they outlive the 14-day expiry (idempotent).

    By default the declared artifacts that carry a kind, plus the metrics file; --all copies everything.
    """

    def body(out, settings, client):
        catalog = run.load_catalog(run._obj(ctx), settings)
        ref = resolve_run(ctx, settings, client, catalog, run_ref, out=out)
        entry = catalog.entries.get(ref.entry_id)
        if ref.backend == "local":
            raise BatchFailure(EXIT_USAGE, f"the outputs of local run {ref.run_id} are on this machine "
                                           f"({local_dir(ref.record)}); keep copies cloud runs' outputs only")
        if ref.state not in (None, "succeeded"):
            out.warn(f"run {ref.run_id} is {ref.state}; keeping what it wrote so far")
        source = _outputs_uri(ref, settings)
        models = run.team_block(settings, "runs").get("models_bucket")
        if source is None:
            raise BatchFailure(EXIT_NOT_FOUND, f"the outputs location of {ref.run_id} is unknown",
                               hint="Set edh.runs.outputsBucket (pai edh init --refresh writes it).")
        if not models:
            raise BatchFailure(EXIT_NOT_FOUND, "the models bucket is unknown",
                               hint="Set edh.runs.modelsBucket (pai edh init --refresh writes it).")
        region = _region(ref, settings)
        s3 = _session_client(settings, "s3", region)
        if s3 is None:
            raise BatchFailure(EXIT_AUTH, "keeping outputs needs your own AWS credentials",
                               hint=f"Your identity needs s3:GetObject on {source} and s3:PutObject on "
                                    f"s3://{models}/{run.OUTPUTS_ROOT}*.")
        bucket, prefix = run.split_s3(source)
        destination = f"s3://{models}/{prefix}"
        data = {"run_id": ref.run_id, "source": source, "kept_uri": destination, "objects": 0, "bytes": 0,
                "already_kept": False}
        try:
            s3.head_object(Bucket=models, Key=f"{prefix}kept.json")
            data["already_kept"] = True
        except Exception as exc:  # noqa: BLE001
            if run._aws_code(exc) not in ("404", "NoSuchKey", "NotFound"):
                raise BatchFailure(EXIT_AUTH, f"cannot read s3://{models}/{prefix}kept.json ({run._aws_code(exc) or type(exc).__name__})",
                                   hint=f"Your identity needs s3:GetObject and s3:PutObject on s3://{models}/"
                                        f"{run.OUTPUTS_ROOT}*.") from None
        if data["already_kept"]:
            out.info(f"Already kept: {destination}")
            return data, lambda d: click.echo(d["kept_uri"])
        reader = run.RecordsReader(settings, None)
        objects = run.list_objects(s3, bucket, prefix, 100000, reader)
        if reader.denied:
            raise BatchFailure(EXIT_AUTH, f"cannot list {source}", hint=_DENIED)
        metrics_file = (entry.outputs.get("metrics") or {}).get("file") if entry else None
        chosen = []
        for item in objects:
            relative = str(item["key"])[len(prefix):]
            if relative == "kept.json" or relative.startswith("partial/"):
                continue
            kinds = [a for a in classify(entry, relative) if a.get("kind")]
            if copy_all or kinds or (metrics_file and relative == metrics_file):
                chosen.append(item)
        if not chosen:
            raise BatchFailure(EXIT_NOT_FOUND, f"nothing to keep under {source}",
                               hint="Check the outputs with: pai edh runs artifacts " + str(ref.run_id))
        for item in chosen:  # managed copies: multipart above 5 GB, server-side
            s3.copy({"Bucket": bucket, "Key": item["key"]}, models, item["key"])
            data["objects"] += 1
            data["bytes"] += int(item.get("size") or 0)
        kept = {"schema": "pai.edh.kept/v1", "run_id": ref.run_id, "entry": ref.entry_id, "source": source,
                "objects": data["objects"], "bytes": data["bytes"], "all": copy_all, "kept_at": run.iso(run._now()),
                "by": batch._user(settings, client)}
        s3.put_object(Bucket=models, Key=f"{prefix}kept.json", Body=json.dumps(kept, indent=2).encode(),
                      ContentType="application/json")
        record = run.read_record(ref.run_id)
        if record is not None:
            record["kept"] = {"uri": destination, "at": kept["kept_at"]}
            run.write_record(record)

        def human(d):
            click.echo(d["kept_uri"])
            out.info(f"Kept {d['objects']} objects ({d['bytes']} bytes); they never expire.")

        return data, human

    batch._run(ctx, "runs.keep", as_json, body)


def _add_local_options(command: click.Command) -> None:
    """``runs rerun --local`` with the local-run options, when ``pai.edh.local_run`` is installed."""
    module = run.local_module()
    if module is None or any(p.name == "local" for p in command.params):
        return
    holder = module.local_options(lambda **kwargs: None)
    command.params.append(click.Option(["--local"], is_flag=True,
                                       help="Run it on this machine's GPU (the recorded settings and inputs)."))
    command.params.extend(reversed(getattr(holder, "__click_params__", [])))


def register(group: click.Group) -> None:
    """Add ``runs`` to the ``pai edh`` group."""
    _add_local_options(rerun_cmd)
    group.add_command(runs_group)
