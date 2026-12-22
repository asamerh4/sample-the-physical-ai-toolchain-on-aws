"""Run ids and where a run's outputs, records and logs live.

A run id is assigned before submission and is also the job name on every backend, so the outputs prefix is known
before the job starts: a consumer can be bound to a producer that is still queued.

- CLI runs: ``<entry>-<yymmdd>-<hhmmss>-<4 hex>`` in UTC (at most 51 characters for a 32-character entry id, inside
  the 52-character bound of EKS job names and the 64-character IAM role names). A clash with a run id already
  known locally draws a new random part.
- ``--name``: ``^[a-z0-9]([a-z0-9-]{0,49}[a-z0-9])?$``.
- Portal runs on AWS Batch (the run contract derives them): ``<entry>-j<first 12 hex of the Batch job id>``,
  stable across retry attempts. On EKS the Job name is the run id.

Layout (the same on every backend):

=============================================================== ===============================================
``s3://<outputs-bucket>/edh-runs/<entry>/<run-id>/``             outputs (the workload's own upload); kept 14 days
``…/partial/``                                                   what the run contract uploads on a failure
``s3://<models-bucket>/edh-runs/<entry>/<run-id>/``              kept copies (``pai edh runs keep``), versioned
``s3://<records-bucket>/v1/runs/<entry>/<run-id>/run.json``      the run record (conditional put); also
                                                                 ``status.json`` and ``heartbeat.json``
``…/v1/logs/<entry>/<run-id>/part-<attempt>-<00001>.log``        redacted log parts, append-only
``…/v1/index/<yyyy-mm>/<entry>/<run-id>.json``                   the index record; the month of ``created_at``
``<state dir>/runs/<run-id>.json``                               the CLI's local record (0600, folder 0700)
``~/pai-runs/<run-id>/{record,outputs,logs}/``                   a local run (``--local``)
=============================================================== ===============================================
"""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Container

from pai.edh.catalog.errors import RunRefused
from pai.edh.catalog.names import ID_RE, MAX_RUN_ID_LENGTH, RUN_ID_RE

OUTPUTS_ROOT = "edh-runs"
RECORDS_ROOT = "v1"
OUTPUTS_EXPIRE_DAYS = 14   # the Foundation's lifecycle rule on the checkpoints bucket
LOCAL_RUNS_DIR = "~/pai-runs"
_RANDOM_TRIES = 32
_STAMP_RE = re.compile(r"-(\d{6})-(\d{6})-([0-9a-f]{4})\Z")
_JOB_ID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\Z")
# Kubernetes label values (EDH writes the user name into edh_JobOwner on every EKS job).
_LABEL_VALUE_RE = re.compile(r"^(?:[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,61}[A-Za-z0-9])?)?\Z")


def _utc(now: datetime | None) -> datetime:
    now = now or datetime.now(timezone.utc)
    return now.astimezone(timezone.utc) if now.tzinfo else now.replace(tzinfo=timezone.utc)


def new_run_id(entry_id: str, *, now: datetime | None = None, taken: Container | Callable | None = None,
               random_hex: Callable[[], str] | None = None) -> str:
    """``<entry>-<yymmdd>-<hhmmss>-<4 hex>``. ``taken`` (a container or a predicate) lists run ids already known
    locally; a clash draws a new random part."""
    if not ID_RE.match(entry_id or ""):
        raise RunRefused(f"{entry_id!r} is not a catalog entry id")
    stamp = _utc(now).strftime("%y%m%d-%H%M%S")
    draw = random_hex or (lambda: secrets.token_hex(2))
    is_taken = taken if callable(taken) else (lambda rid: taken is not None and rid in taken)
    for _ in range(_RANDOM_TRIES):
        run_id = f"{entry_id}-{stamp}-{draw()}"
        if not RUN_ID_RE.match(run_id):
            raise RunRefused(f"internal error: generated run id {run_id!r} is invalid")
        if not is_taken(run_id):
            return run_id
    raise RunRefused("could not find an unused run id; try again in a second")


def new_pipeline_run_id(pipeline_id: str, **kwargs) -> str:
    """Pipeline runs use the same shape: ``<pipeline>-<yymmdd>-<hhmmss>-<4 hex>``."""
    return new_run_id(pipeline_id, **kwargs)


def check_run_name(name: str) -> str:
    """Validate ``--name``: lowercase letters, digits and ``-``, at most 51 characters, starting and ending with
    a letter or digit."""
    if not isinstance(name, str) or not RUN_ID_RE.match(name):
        raise RunRefused(f"--name {name!r}: a run id is lowercase letters, digits and '-', at most "
                         f"{MAX_RUN_ID_LENGTH} characters, starting and ending with a letter or digit")
    return name


def portal_run_id(entry_id: str, batch_job_id: str) -> str:
    """The run id the run contract derives for a portal run on AWS Batch: ``<entry>-j<12 hex>``."""
    if not _JOB_ID_RE.match(batch_job_id or ""):
        raise ValueError(f"{batch_job_id!r} is not an AWS Batch job id")
    return f"{entry_id}-j{batch_job_id.replace('-', '').lower()[:12]}"


def run_timestamp(run_id: str) -> datetime | None:
    """The UTC time inside a CLI run id, or None for other run ids (portal runs, ``--name``)."""
    match = _STAMP_RE.search(run_id or "")
    if not match:
        return None
    try:
        return datetime.strptime(match.group(1) + match.group(2), "%y%m%d%H%M%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def entry_of(run_id: str, entry_ids) -> str | None:
    """The entry a run id belongs to (the longest entry id that prefixes it), or None."""
    matches = [e for e in entry_ids if run_id.startswith(e + "-")]
    return max(matches, key=len) if matches else None


def valid_label_value(user: str | None) -> bool:
    """Whether an EDH user name can be a Kubernetes label value, which EDH needs for every EKS job."""
    return bool(user) and bool(_LABEL_VALUE_RE.match(user))


def outputs_expire_on(created_at: datetime, days: int = OUTPUTS_EXPIRE_DAYS) -> str:
    """The date (UTC) after which the outputs bucket's lifecycle rule removes a run's outputs."""
    return (_utc(created_at) + timedelta(days=days)).date().isoformat()


def _uri(bucket: str | None, key: str) -> str | None:
    return f"s3://{bucket}/{key}" if bucket else None


@dataclass(frozen=True)
class RunLayout:
    """Where one run's outputs and records live. Buckets that are not known yet stay None."""

    entry: str
    run_id: str
    outputs_bucket: str | None = None
    records_bucket: str | None = None
    models_bucket: str | None = None

    def __post_init__(self):
        if not ID_RE.match(self.entry or ""):
            raise ValueError(f"{self.entry!r} is not a catalog entry id")
        if not RUN_ID_RE.match(self.run_id or ""):
            raise ValueError(f"{self.run_id!r} is not a run id")

    # outputs
    @property
    def prefix(self) -> str:
        """``edh-runs/<entry>/<run-id>``: the value of ``{outputs.prefix}`` (no trailing slash)."""
        return f"{OUTPUTS_ROOT}/{self.entry}/{self.run_id}"

    @property
    def uri(self) -> str | None:
        """``s3://<bucket>/edh-runs/<entry>/<run-id>``: the value of ``{outputs.uri}``."""
        return _uri(self.outputs_bucket, self.prefix)

    @property
    def folder_uri(self) -> str | None:
        """The outputs folder with its trailing slash: what a consumer's input is bound to."""
        return _uri(self.outputs_bucket, self.prefix + "/")

    @property
    def partial_prefix(self) -> str:
        return f"{self.prefix}/partial/"

    @property
    def kept_uri(self) -> str | None:
        return _uri(self.models_bucket, self.prefix + "/")

    def placeholders(self) -> dict:
        """The run-time placeholder values (``{run.id}``, ``{outputs.prefix}``, ``{outputs.uri}``,
        ``{outputs.bucket}``)."""
        values = {"run.id": self.run_id, "outputs.prefix": self.prefix}
        if self.outputs_bucket:
            values["outputs.uri"] = self.uri
            values["outputs.bucket"] = self.outputs_bucket
        return values

    def render(self, template: str) -> str:
        """Render an ``outputs.env`` template. Raises ValueError when it needs a bucket that is not known."""
        from pai.edh.catalog.names import PLACEHOLDER_RE

        values = self.placeholders()

        def replace(match):
            name = match.group(1)
            if name not in values:
                raise ValueError(f"{{{name}}} needs the outputs bucket, which is not known here")
            return values[name]

        return PLACEHOLDER_RE.sub(replace, template)

    def outputs_env(self, templates: dict) -> list:
        """``[{name, value}]`` for an entry's ``outputs.env`` (legacy mode: the CLI sends them), sorted by name."""
        return [{"name": name, "value": self.render(templates[name])} for name in sorted(templates)]

    # records
    @property
    def records_prefix(self) -> str:
        return f"{RECORDS_ROOT}/runs/{self.entry}/{self.run_id}/"

    @property
    def run_key(self) -> str:
        return self.records_prefix + "run.json"

    @property
    def status_key(self) -> str:
        return self.records_prefix + "status.json"

    @property
    def heartbeat_key(self) -> str:
        return self.records_prefix + "heartbeat.json"

    @property
    def logs_prefix(self) -> str:
        return f"{RECORDS_ROOT}/logs/{self.entry}/{self.run_id}/"

    def log_part_key(self, attempt, number: int) -> str:
        """``…/part-<attempt>-<00001>.log``. ``attempt`` is the Batch attempt or the EKS pod suffix."""
        attempt_text = str(attempt)
        if not re.match(r"^[A-Za-z0-9]{1,16}\Z", attempt_text):
            raise ValueError(f"invalid attempt {attempt!r}")
        if not 1 <= int(number) <= 99999:
            raise ValueError("log part numbers run from 1 to 99999")
        return f"{self.logs_prefix}part-{attempt_text}-{int(number):05d}.log"

    def index_key(self, created_at: datetime) -> str:
        """``v1/index/<yyyy-mm>/<entry>/<run-id>.json``, the month of the run's ``created_at``."""
        return f"{RECORDS_ROOT}/index/{_utc(created_at).strftime('%Y-%m')}/{self.entry}/{self.run_id}.json"

    @property
    def records_uri(self) -> str | None:
        return _uri(self.records_bucket, self.records_prefix)

    # local
    def local_dir(self, base: str | Path = LOCAL_RUNS_DIR) -> Path:
        return Path(str(base)).expanduser() / self.run_id

    def local_record(self, state_dir: str | Path) -> Path:
        return Path(state_dir) / "runs" / f"{self.run_id}.json"
