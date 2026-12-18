"""`pai edh desktop`: GPU desktops on an existing EDH cluster.

Commands: create, list, show, wait, start, stop, delete, schedule, resize, connect.

Ownership
    Every call uses the signed-in user's own EDH token, and EDH scopes desktop
    calls to that user. The CLI also resolves every NAME or --uuid against the
    user's own desktop list before it calls anything else, so it never acts on
    another user's desktop. The CLI never asks EDH to act on behalf of someone else.

Availability options (per desktop, ``create --availability``)
    workday    The default. Monday to Friday, inside a window in cluster time
               (08:00-19:00 UTC unless edh.workdayWindow says otherwise), EDH
               starts the desktop when it is stopped and keeps it running; after
               the window it stops the desktop once it is idle. Weekends are off.
    on-demand  Never started automatically; EDH stops the desktop once idle.
    reserved   Launched into a targeted capacity reservation, in a subnet of the
               reservation's Availability Zone (edh.reserved in config.json).
               EDH keeps no per-desktop record of this, so the CLI remembers its
               reserved desktops in a local file next to its other state.

Capacity fallback
    When EDH refuses a start because AWS has no capacity for the instance type,
    ``start`` offers to resize the stopped desktop to the next type in
    edh.fallbackInstanceTypes that the desktop's profile allows, and retries
    once. The desktop keeps its Availability Zone. Reserved desktops are never
    resized, because a resized reserved desktop no longer matches its
    reservation: those this computer recorded, those whose start AWS refused for
    the reservation's capacity, and those that EC2 reports as pinned (read with
    the caller's AWS credentials). A desktop with the reservation's instance type
    that none of these settles is not resized automatically either.

Reserved creates
    Before a reserved create, ``create`` shows the reservation's seat use from
    AWS (ec2:DescribeCapacityReservations, the caller's credentials, read only)
    and warns when no seat is free or when this computer already records as many
    reserved desktops as the reservation has seats.

Connection files
    ``connect`` downloads the desktop's ``.dcv`` file, writes it with mode 0600
    into a private cache directory, hands it to the native Amazon DCV client and
    deletes it after a short hand-off delay. The file carries a short-lived
    connection credential, so it is never printed. EDH's files set
    ``certificatevalidationpolicy=accept-untrusted``; the CLI raises that to
    ``ask-user`` (or ``strict``), so the client never accepts an untrusted gateway
    certificate silently. EDH publishes no reference fingerprint for the DCV
    gateway's own certificate (its load balancer passes TLS through, so neither
    the portal pin nor the portal certificate covers it): prefer a gateway
    certificate that the DCV client trusts, and ``--cert-policy strict``.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import click

from pai.edh import availability as _availability
from pai.edh import pricing as _pricing
from pai.edh.client import EdhCapacityError, EdhError, is_capacity_error as _capacity_text
from pai.edh.config import CLUSTER_ID_RE, USER_RE, EdhConfigError
from pai.edh.config import parse_window as _config_window
from pai.edh.credentials import parse_time as _parse_time
from pai.edh.credentials import redact as _redact_text
from pai.edh.credentials import state_dir as _state_dir
from pai.edh.output import (  # noqa: F401 - the exit codes are re-exported for cmd_share and the tests
    EXIT_ABORTED, EXIT_AUTH, EXIT_CONFLICT, EXIT_EDH_ERROR as EXIT_EDH, EXIT_NAMES, EXIT_NOT_FOUND, EXIT_OK,
    EXIT_TIMEOUT, EXIT_TRANSPORT, EXIT_USAGE, emit, resolve_format,
)

AVAILABILITY = ("workday", "on-demand", "reserved")
DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
NAME_RE = re.compile(r"^[A-Za-z0-9]{1,32}$")
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
WINDOW_RE = re.compile(r"^(\d{1,2}):(\d{2})-(\d{1,2}):(\d{2})$")
DURATION_RE = re.compile(r"^(\d+)\s*([smh]?)$")
REQUEST_ID_RE = re.compile(r"\s*\(Request ID:\s*[^)]*\)\s*$")
GONE_RE = re.compile(r"unable to (?:find|retrieve) this session|session not found or not owned", re.IGNORECASE)
# A start refused for the reservation's capacity proves that the instance is pinned to a reservation.
RESERVATION_REFUSAL_RE = re.compile(r"ReservationCapacityExceeded|capacity reservation|reserved capacity", re.IGNORECASE)
INSTANCE_ID_RE = re.compile(r"^i-[0-9a-f]{8,17}$")
CAPACITY_RESERVATION_ID_RE = re.compile(r"^cr-[0-9a-f]{8,17}$")

LINUX_DESKTOP_LIMIT = 4          # EDH's per-user limit of active Linux desktops (stopped ones count)
MIN_POLL_SECONDS = 15
DEFAULT_POLL_SECONDS = 30
UUID_LOOKUP_ATTEMPTS = 3
UUID_LOOKUP_DELAY = 10
DCV_FILE_LIMIT = 16 * 1024
DCV_STALE_SECONDS = 300
DCV_HANDOFF_SECONDS = 15
DCV_POLICIES = {"accept-untrusted": 0, "ask-user": 1, "strict": 2}

P_LIST = "/api/dcv/virtual_desktops/list"
P_STATE = "/api/dcv/virtual_desktops/session_state"
P_CREATE = "/api/dcv/virtual_desktops/create"
P_START = "/api/dcv/virtual_desktops/start"
P_STOP = "/api/dcv/virtual_desktops/stop"
P_DELETE = "/api/dcv/virtual_desktops/delete"
P_SCHEDULE = "/api/dcv/virtual_desktops/schedule"
P_RESIZE = "/api/dcv/virtual_desktops/resize"
P_CONNECTION_FILE = "/api/dcv/virtual_desktops/connection_file"
P_SPECS = "/api/dcv/virtual_desktops/instance_type_specs"
P_PERMISSIONS = "/api/user/resources_permissions"

# Indirections that the tests replace.
_sleep = time.sleep
_now = time.monotonic


def _interactive() -> bool:
    return sys.stdin.isatty()


def _redact(text) -> str:
    return _redact_text(str(text))


# ---------------------------------------------------------------------------
# Invocation context, errors and output
# ---------------------------------------------------------------------------

class Exit(Exception):
    """A clean, expected end of a command with an exit code and a message."""

    def __init__(self, code, message, hint=None, data=None, stage=None, edh_status=None, request_id=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint
        self.data = data
        self.stage = stage
        self.edh_status = edh_status
        self.request_id = request_id


def edh_message(err) -> str:
    """EDH's error text without the trailing request id."""
    text = getattr(err, "message", None) or (err.args[0] if getattr(err, "args", None) else "") or str(err)
    return REQUEST_ID_RE.sub("", str(text)).strip()


def is_capacity_error(err) -> bool:
    """EDH reports missing EC2 capacity only as a sentence (usually with HTTP 500)."""
    return isinstance(err, EdhCapacityError) or _capacity_text(edh_message(err))


def exit_from_edh(err, stage=None, data=None) -> Exit:
    """Map an EdhError to the documented exit codes (the client's classification decides)."""
    status = getattr(err, "status", None)
    message = edh_message(err)
    try:
        code = int(getattr(err, "exit_code", EXIT_EDH))
    except (TypeError, ValueError):
        code = EXIT_EDH
    hint = None
    if GONE_RE.search(message):
        code = EXIT_NOT_FOUND
        message = f"EDH no longer lists this desktop for you ({message})"
        hint = "See `pai edh desktop list`."
    elif code == EXIT_AUTH:
        hint = "Run `pai edh login` if your session expired; ask an EDH administrator if access is missing."
    elif code == EXIT_TRANSPORT:
        hint = ("Check the portal URL, your network path to EDH and the TLS settings"
                " (edh.caBundle or edh.tlsPinSha256).")
    return Exit(code, message or "EDH request failed", hint=hint, data=data, stage=stage,
                edh_status=status, request_id=getattr(err, "request_id", None))


class Run:
    """One `pai edh` invocation: settings, client, output mode, warnings and exit handling.

    Tests inject ``settings`` and ``client`` through ``ctx.obj``.
    """

    def __init__(self, ctx, command, as_json=False):
        self.ctx = ctx
        self.command = command
        self.obj = ctx.obj if isinstance(ctx.obj, dict) else {}
        self.json = resolve_format(bool(as_json or self.obj.get("json"))) == "json"
        self.warnings = []
        self._settings = self.obj.get("settings")
        self._client = self.obj.get("client")
        self._store = self.obj.get("store")

    # -- connection -------------------------------------------------------

    @property
    def settings(self):
        if self._settings is None:
            self._connect()
        return self._settings

    @property
    def client(self):
        if self._client is None:
            self._connect()
        return self._client

    def _connect(self):
        from pai.edh.client import EdhClient
        from pai.edh.config import load_settings

        if self._settings is None:
            try:
                self._settings = load_settings(cluster_id=self.obj.get("cluster_id"))
            except (ValueError, KeyError, OSError) as exc:
                raise Exit(EXIT_USAGE, f"EDH is not configured: {exc}",
                           hint="Run `pai edh login --endpoint https://<portal-host> --cluster-id <cluster_id>` with the values of your sign-in instructions, or `pai edh init` once per team.")
        if self._client is None:
            # The client finds the token in the layered store and renews it when it gets close to expiry.
            self._client = EdhClient(self._settings, store=self._store)
            self._store = getattr(self._client, "store", None)
        self.obj["settings"], self.obj["client"] = self._settings, self._client

    @property
    def user(self) -> str:
        """The signed-in EDH user: the configured name, else the user of the stored token."""
        user = getattr(self.settings, "user", None)
        store = self._store or getattr(self.client, "store", None)
        if not user and store is not None:
            user = getattr(store.get(), "user", None)
        if not user:
            raise Exit(EXIT_AUTH, "no EDH user is configured", hint="Run `pai edh login`.")
        return user

    # -- messages ---------------------------------------------------------

    def warn(self, message):
        text = _redact(message)
        self.warnings.append(text)
        click.secho(f"warning: {text}", fg="yellow", err=True)

    def note(self, message):
        click.echo(_redact(message), err=True)

    def confirm(self, question, yes):
        """Ask before a change. Without a terminal (or with --json) --yes is required."""
        if yes:
            return
        if self.json or not _interactive():
            raise Exit(EXIT_USAGE, "this command needs confirmation: re-run it with --yes",
                       hint="Confirmation prompts need an interactive terminal; --json never prompts.")
        if not click.confirm(_redact(question), default=False, err=True):
            raise Exit(EXIT_ABORTED, "aborted, nothing was changed")

    # -- execution --------------------------------------------------------

    def execute(self, fn):
        """Run fn() -> (data, lines), render the result and exit with the documented code."""
        try:
            data, lines = fn()
        except Exit as exc:
            failure = exc
        except EdhError as exc:
            failure = exit_from_edh(exc)
        except EdhConfigError as exc:
            failure = Exit(EXIT_USAGE, str(exc), hint="Check the edh block in config.json, or run `pai edh login`.")
        else:
            self._store_warnings()
            self._finish_ok(data, lines)
            return
        self._store_warnings()
        self._finish_error(failure)

    def _store_warnings(self):
        """Surface what the token store noted (for example a refused renewal) once."""
        store = self._store or getattr(self._client, "store", None)
        for message in list(getattr(store, "warnings", None) or []):
            if _redact(message) not in self.warnings:
                self.warn(message)

    def _finish_ok(self, data, lines):
        if self.json:
            emit(data, "json", command=self.command, warnings=self.warnings)
            return
        for line in lines or ():
            click.echo(_redact(line))

    def _finish_error(self, exc):
        message = _redact(exc.message)
        if self.json:
            error = {"code": EXIT_NAMES.get(exc.code, EXIT_NAMES[EXIT_EDH]), "exit": exc.code, "message": message}
            if exc.hint:
                error["hint"] = _redact(exc.hint)
            if exc.stage:
                error["stage"] = exc.stage
            if exc.edh_status:
                error["edh_status"] = exc.edh_status
            if exc.request_id:
                error["edh_request_id"] = exc.request_id
            emit(exc.data, "json", command=self.command, warnings=self.warnings, error=error, ok=False)
        else:
            click.secho(f"error: {message}", fg="red", err=True)
            if exc.hint:
                click.echo(_redact(exc.hint), err=True)
            if exc.request_id:
                click.echo(f"EDH request id: {exc.request_id}", err=True)
        self.ctx.exit(exc.code)


def json_option(f):
    return click.option("--json", "as_json", is_flag=True, default=False,
                        help="Print one JSON document (envelope pai.edh/v1) instead of text.")(f)


def yes_option(f):
    return click.option("--yes", "-y", is_flag=True, default=False,
                        help="Do not ask for confirmation (required without a terminal).")(f)


def uuid_option(f):
    return click.option("--uuid", default=None, metavar="UUID",
                        help="Address the desktop by uuid instead of NAME.")(f)


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------

def parse_duration(text, label="duration") -> int:
    """'90s', '30m', '2h' or plain seconds -> seconds."""
    match = DURATION_RE.fullmatch(str(text).strip().lower())
    if not match:
        raise Exit(EXIT_USAGE, f"{label} {text!r}: use seconds or a number with s, m or h, for example 30m")
    value, unit = int(match.group(1)), match.group(2) or "s"
    return value * {"s": 1, "m": 60, "h": 3600}[unit]


def hhmm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def parse_window(text):
    """'HH:MM-HH:MM' in cluster time -> (start_minute, stop_minute); refuses overnight windows."""
    if not WINDOW_RE.fullmatch(str(text).strip()):
        raise Exit(EXIT_USAGE, f"--window {text!r}: use HH:MM-HH:MM in cluster time, for example 08:00-19:00")
    try:
        return _config_window(text)
    except EdhConfigError as exc:
        raise Exit(EXIT_USAGE, f"--window: {exc}",
                   hint="EDH has no overnight windows: use on-demand for desktops that run overnight,"
                        " or a window inside one day such as 06:00-23:00.")


def parse_time(value):
    """ISO 8601 -> aware datetime, or None when absent or unreadable."""
    try:
        return _parse_time(value)
    except (TypeError, ValueError):
        return None


def cluster_tz(settings) -> str:
    return getattr(settings, "schedule_timezone", None) or "UTC"


def local_view(start, stop, settings) -> str:
    """The cluster window in the caller's local time today, for orientation only."""
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(cluster_tz(settings))
    except Exception:  # zoneinfo data missing (for example Windows without tzdata)
        return ""
    today = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    a = (today + timedelta(minutes=start)).astimezone()
    b = (today + timedelta(minutes=stop)).astimezone()
    if a.utcoffset() == today.utcoffset():
        return ""
    return f"{a:%H:%M}-{b:%H:%M} {a.tzname() or 'local time'}"


# ---------------------------------------------------------------------------
# Schedules
# ---------------------------------------------------------------------------

def parse_schedule(value):
    """EDH's stored schedule (JSON text or dict) -> {day: {start, stop}}, or None."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    if not isinstance(value, dict):
        return None
    days = {}
    for day in DAYS:
        entry = value.get(day)
        if not isinstance(entry, dict):
            return None
        try:
            days[day] = {"start": int(entry.get("start")), "stop": int(entry.get("stop"))}
        except (TypeError, ValueError):
            return None
    return days


def preset_of(schedule) -> str:
    """workday, on-demand, always or custom (unknown when EDH sent no readable schedule)."""
    days = parse_schedule(schedule)
    return _availability.classify_schedule(days) if days is not None else "unknown"


def describe_schedule(days, settings=None):
    out = {"preset": preset_of(days), "cluster_tz": cluster_tz(settings)}
    window = _availability.window_of(days) if days is not None else None
    if window:
        out["window"] = _availability.format_window(window)
    if days is not None:
        out["days"] = days
    return out


def schedule_label(desc) -> str:
    preset = desc.get("preset", "unknown")
    return f"{preset} {desc['window']} {desc.get('cluster_tz', 'UTC')}" if desc.get("window") else preset


def build_schedule(option, window):
    """The 7-day EDH schedule for an availability option (rules in pai.edh.availability)."""
    days = parse_schedule(_availability.schedule_for(option, window=window))
    if days is None:  # pragma: no cover - schedule_for always returns seven days
        raise Exit(EXIT_EDH, f"internal error: no valid 7-day schedule for {option!r}")
    return days


def default_window(settings):
    window = getattr(settings, "workday_window", None) or (480, 1140)
    return int(window[0]), int(window[1])


def schedule_warnings(run, preset, window):
    if preset == "workday" and window:
        local = local_view(*window, run.settings)
        run.note(f"Workday window {_availability.format_window(window)} {cluster_tz(run.settings)}, Monday to Friday"
                 + (f" (today {local})" if local else "")
                 + ". EDH starts the desktop inside the window, also about 2 h after you stop it there,"
                   " and stops it once idle after the window.")
    elif preset == "on-demand":
        run.note("On-demand: EDH never starts this desktop by itself and stops it once idle"
                 " (no DCV connection, CPU under 15 %, GPU under 10 %), at the earliest 2 h after it started.")


# ---------------------------------------------------------------------------
# Local record of reserved desktops (EDH does not store it)
# ---------------------------------------------------------------------------

def state_dir() -> Path:
    """The CLI's owner-only state directory (PAI_EDH_STATE_DIR, XDG_CONFIG_HOME or ~/.config/pai/edh)."""
    return Path(_state_dir())


class DesktopRecords:
    """``<state dir>/<cluster-id>.desktops.json`` (mode 0600): which desktops are reserved.

    Holds identifiers only (desktop uuid and name, reservation id, subnet id,
    instance type, end date), never credentials.
    """

    def __init__(self, settings):
        cluster = str(getattr(settings, "cluster_id", "") or "")
        if not cluster:
            raise Exit(EXIT_USAGE, "the EDH cluster id is not set",
                       hint="Run `pai edh login` (it remembers the cluster), pass --cluster-id or set PAI_EDH_CLUSTER.")
        if not CLUSTER_ID_RE.fullmatch(cluster):
            raise Exit(EXIT_USAGE, f"invalid EDH cluster id {cluster!r}")
        self.path = state_dir() / f"{cluster}.desktops.json"

    def load(self) -> dict:
        try:
            with open(self.path, encoding="utf-8") as fh:
                data = json.load(fh)
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            return {}
        desktops = data.get("desktops") if isinstance(data, dict) else None
        return desktops if isinstance(desktops, dict) else {}

    def get(self, uuid):
        record = self.load().get(uuid)
        return record if isinstance(record, dict) else None

    def _save(self, desktops):
        directory = self.path.parent
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, tmp = tempfile.mkstemp(prefix=".desktops-", suffix=".json", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"schema_version": 1, "desktops": desktops}, fh, indent=2, sort_keys=True)
                fh.write("\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def put(self, uuid, record):
        desktops = self.load()
        desktops[uuid] = record
        self._save(desktops)

    def remove(self, uuid):
        desktops = self.load()
        if desktops.pop(uuid, None) is not None:
            self._save(desktops)

    def prune(self, active_uuids):
        desktops = self.load()
        keep = {u: r for u, r in desktops.items() if u in active_uuids}
        if len(keep) != len(desktops):
            self._save(keep)


def reservation_settings(settings) -> dict:
    reserved = getattr(settings, "reserved", None)
    return reserved if isinstance(reserved, dict) else {}


def reserved_state(record, raw, settings):
    """'yes' (recorded), 'maybe' (same type as the reservation, no record) or 'no'."""
    if record and record.get("availability") == "reserved":
        return "yes"
    reserved = reservation_settings(settings)
    if reserved.get("instance_type") and raw.get("instance_type") == reserved.get("instance_type"):
        return "maybe"
    return "no"


def _aws_session(settings):
    """A boto3 session with the caller's own AWS credentials, or None (``pai.edh.pricing.aws_session``)."""
    return _pricing.aws_session(settings)


def _client_error_code(exc) -> str:
    return str((getattr(exc, "response", None) or {}).get("Error", {}).get("Code") or type(exc).__name__)


def pinned_by_ec2(run, raw):
    """What EC2 says about the desktop's instance, read with the caller's own AWS credentials: True when it is
    pinned to a capacity reservation (a target or ``capacity-reservations-only``), False when it is not, None when
    that cannot be read (no AWS credentials, no permission, no instance id). Read only."""
    instance_id = str(raw.get("instance_id") or "")
    if not INSTANCE_ID_RE.fullmatch(instance_id):
        return None
    session = _aws_session(run.settings)
    if session is None:
        return None
    try:
        reply = session.client("ec2").describe_instances(InstanceIds=[instance_id])
    except Exception:  # noqa: BLE001 - no permission, throttling, another account: unknown
        return None
    for reservation in reply.get("Reservations") or []:
        for instance in reservation.get("Instances") or []:
            spec = instance.get("CapacityReservationSpecification") or {}
            target = spec.get("CapacityReservationTarget") or {}
            return bool(instance.get("CapacityReservationId") or target.get("CapacityReservationId")
                        or target.get("CapacityReservationResourceGroupArn")
                        or spec.get("CapacityReservationPreference") == "capacity-reservations-only")
    return None


def reservation_seats(run, reservation_id):
    """``{total, available, state}`` of a capacity reservation, read with the caller's own AWS credentials, or
    ``(None, reason)`` when it cannot be read. Read only (ec2:DescribeCapacityReservations)."""
    if not CAPACITY_RESERVATION_ID_RE.fullmatch(str(reservation_id or "")):
        return None, "the reservation id is not of the form cr-<id>"
    session = _aws_session(run.settings)
    if session is None:
        return None, "no AWS credentials"
    try:
        items = session.client("ec2").describe_capacity_reservations(
            CapacityReservationIds=[reservation_id]).get("CapacityReservations") or []
    except Exception as exc:  # noqa: BLE001 - reported as unknown, the command continues
        return None, f"ec2:DescribeCapacityReservations failed ({_client_error_code(exc)})"
    if not items:
        return None, "AWS does not list it"
    item = items[0]
    try:
        total, available = int(item.get("TotalInstanceCount")), int(item.get("AvailableInstanceCount"))
    except (TypeError, ValueError):
        return None, "AWS reported no seat counts"
    return {"total": total, "available": available, "state": item.get("State")}, None


def reservation_seat_use(run, reservation_id):
    """Seat use of the reservation before a reserved create: ``(view, summary line)``, with warnings.

    AWS's seat counts come first (the caller's own credentials, read only). The local record of reserved desktops
    covers this computer only: EDH keeps no per-desktop record, and any EDH user may name the reservation."""
    try:
        recorded = sum(1 for r in DesktopRecords(run.settings).load().values()
                       if isinstance(r, dict) and r.get("availability") == "reserved"
                       and r.get("capacity_reservation_id") == reservation_id)
    except Exit:
        recorded = 0
    seats, why = reservation_seats(run, reservation_id)
    view = {"capacity_reservation_id": reservation_id, "recorded_on_this_computer": recorded,
            "source": "aws" if seats else "local"}
    if seats is None:
        view["unknown_because"] = why
        return view, (f"Reservation {reservation_id}: seat use unknown ({why}); this computer records {recorded} "
                      "reserved desktop(s) for it, other computers and users are not counted")
    used = max(seats["total"] - seats["available"], 0)
    view.update(total=seats["total"], available=seats["available"], in_use=used, state=seats["state"])
    if seats["state"] and seats["state"] != "active":
        run.warn(f"reservation {reservation_id} is {seats['state']}, not active: EDH cannot launch into it")
    elif seats["available"] <= 0:
        run.warn(f"reservation {reservation_id} has no free seat right now: the new desktop starts only once a "
                 "reserved desktop stops")
    if recorded >= seats["total"]:
        run.warn(f"this computer already records {recorded} reserved desktop(s) for {reservation_id}, which has "
                 f"{seats['total']} seat(s): with more pinned desktops than seats, a start is no longer guaranteed")
    return view, f"Reservation {reservation_id}: {used} of {seats['total']} seats in use"


# ---------------------------------------------------------------------------
# EDH reads
# ---------------------------------------------------------------------------

def list_desktops(run, active=True, uuid=None) -> dict:
    """The caller's own desktops, {uuid: EDH record}. EDH requires is_active."""
    params = {"is_active": "true" if active else "false"}
    if uuid:
        params["session_uuid"] = uuid
    message = run.client.request("GET", P_LIST, params=params)
    if isinstance(message, dict):
        items = message.values()
    elif isinstance(message, list):
        items = message
    else:
        raise Exit(EXIT_EDH, "unexpected reply from EDH's desktop list")
    out = {}
    for raw in items:
        if isinstance(raw, dict) and raw.get("session_uuid"):
            out[str(raw["session_uuid"])] = raw
    return out


def resolve_desktop(run, name=None, uuid=None, desktops=None) -> dict:
    """Find NAME or --uuid among the caller's own active desktops (never anyone else's)."""
    if uuid and not UUID_RE.fullmatch(uuid):
        raise Exit(EXIT_USAGE, f"--uuid {uuid!r} is not a desktop uuid")
    if not name and not uuid:
        raise Exit(EXIT_USAGE, "name the desktop: NAME or --uuid UUID")
    if desktops is None:
        # EDH lists only the caller's desktops; with a uuid it returns that one (one connection token, not N).
        desktops = list_desktops(run, uuid=uuid)
    if uuid:
        found = desktops.get(uuid) or desktops.get(uuid.lower())
        if not found:
            raise Exit(EXIT_NOT_FOUND, f"desktop {uuid} is not one of your active desktops",
                       hint="The CLI acts only on your own desktops; see `pai edh desktop list`.")
        if name and found.get("session_name") != name:
            raise Exit(EXIT_USAGE, f"--uuid {uuid} is desktop {found.get('session_name')!r}, not {name!r}")
        return found
    matches = [d for d in desktops.values() if d.get("session_name") == name]
    if not matches:
        names = sorted({str(d.get("session_name")) for d in desktops.values()})
        raise Exit(EXIT_NOT_FOUND, f"you have no active desktop named {name!r}",
                   hint=("Your desktops: " + ", ".join(names)) if names else "Create one with `pai edh desktop create`.")
    if len(matches) > 1:
        raise Exit(EXIT_USAGE, f"{len(matches)} of your desktops are named {name!r}; pick one with --uuid",
                   hint="Candidates: " + ", ".join(sorted(str(d.get("session_uuid")) for d in matches)))
    return matches[0]


def live_state(run, uuid) -> dict:
    """{state, ssm_ping, current_session_uuid?} for a uuid already checked against the caller's list."""
    message = run.client.request("GET", P_STATE, params={"session_uuid": uuid})
    entry = message.get(uuid) if isinstance(message, dict) else None
    return entry if isinstance(entry, dict) else {}


def instance_specs(run, types) -> dict:
    """{type: {vcpu, gpu, gpu_frac, arch, ...}}; {} when EDH cannot tell."""
    wanted = sorted({t for t in types if t})
    if not wanted:
        return {}
    try:
        message = run.client.request("GET", P_SPECS, params={"instance_types": ",".join(wanted)})
    except EdhError as exc:
        run.warn(f"could not read instance type details from EDH: {edh_message(exc)}")
        return {}
    return {k: v for k, v in message.items() if isinstance(v, dict)} if isinstance(message, dict) else {}


def single_gpu_problem(itype, spec):
    """None when the type fits a desktop: at most one whole GPU (CPU-only is fine)."""
    if not spec:
        return None
    try:
        gpus = int(spec.get("gpu") or 0)
    except (TypeError, ValueError):
        gpus = 0
    if spec.get("gpu_frac"):
        return f"{itype} has a fractional GPU; PAI desktops use whole GPUs"
    if gpus > 1:
        return (f"{itype} has {gpus} GPUs; PAI desktops use at most one GPU"
                " (EDH never idle-stops multi-GPU desktops)")
    return None


def _json_field(value, default):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return default
    return value if value is not None else default


def _int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _stack(raw) -> dict:
    profile = raw.get("profile") if isinstance(raw.get("profile"), dict) else {}
    allowed = _json_field(profile.get("allowed_instance_types"), {})
    return {
        "id": raw.get("id"),
        "name": raw.get("stack_name"),
        "arch": raw.get("ami_arch"),
        "base_os": raw.get("ami_base_os"),
        "os_family": raw.get("os_family") or "linux",
        "root_size_gb": _int(raw.get("ami_root_disk_size")),
        "max_root_size_gb": _int(profile.get("max_root_size")),
        "allowed_instance_types": allowed if isinstance(allowed, dict) else {},
        "projects": [p for p in (raw.get("allowed_projects") or []) if isinstance(p, str)],
        "budget_linked": any(raw.get("allowed_aws_budgets") or []),
        "share_scope": raw.get("share_scope"),
        "created_by": raw.get("created_by"),
    }


def stack_catalog(run):
    """The software stacks this user may launch (EDH's per-user view), or None when EDH does not say.

    Only the user-level endpoint is used; the admin catalog endpoints are not for desktop users.
    """
    try:
        message = run.client.request("GET", P_PERMISSIONS,
                                     params={"virtual_desktops": "all", "exclude_columns": "thumbnail"})
    except EdhError as exc:
        reason = edh_message(exc)
    else:
        stacks = message.get("software_stacks") if isinstance(message, dict) else None
        if isinstance(stacks, list):
            return [_stack(s) for s in stacks if isinstance(s, dict)]
        reason = "unexpected reply"
    run.warn(f"EDH did not list your software stacks ({reason}); the stack, type, disk and project are"
             " then checked by EDH only")
    return None


def choose_stack(run, catalog, wanted, arch):
    """Match --stack (id or exact name) in the catalog; disambiguate names by architecture."""
    wanted = str(wanted).strip()
    if wanted.isdigit():
        matches = [s for s in catalog if str(s["id"]) == wanted]
    else:
        matches = [s for s in catalog if s["name"] == wanted]
        if len(matches) > 1 and arch:
            matches = [s for s in matches if s["arch"] == arch] or matches
    if not matches:
        names = sorted({f"{s['name']} (id {s['id']}, {s['arch']})" for s in catalog})
        raise Exit(EXIT_NOT_FOUND, f"software stack {wanted!r} is not available to you",
                   hint=("Stacks you can use: " + "; ".join(names)) if names else
                   "Ask an EDH administrator to add you to the PAI desktop project (one-time setup step OP-C4.1).")
    if len(matches) > 1:
        raise Exit(EXIT_USAGE, f"{len(matches)} stacks are named {wanted!r}; pass --stack with the id",
                   hint="Candidates: " + "; ".join(f"id {s['id']} ({s['arch']})" for s in matches))
    return matches[0]


EDH_INSTALLER = "SOCA_DEFAULT_INSTALLER"   # created_by of the stacks EDH's installer seeds
GPU_STACK_OS, GPU_STACK_ARCH = "ubuntu2404", "x86_64"


def is_pai_gpu_stack(s) -> bool:
    """A PAI GPU stack: named pai-*, Ubuntu 24.04 x86_64, offered to users (not an image-test candidate)."""
    name = str(s.get("name") or "")
    return (name.startswith("pai-") and not name.endswith("-candidate") and s.get("share_scope") != "none"
            and s.get("base_os") in (None, GPU_STACK_OS) and s.get("arch") in (None, GPU_STACK_ARCH))


def is_edh_ubuntu_stack(s) -> bool:
    """EDH's own default Ubuntu 24.04 x86_64 stack (seeded by EDH's installer)."""
    return (s.get("created_by") == EDH_INSTALLER and s.get("base_os") == GPU_STACK_OS
            and s.get("arch") == GPU_STACK_ARCH)


def default_stack(catalog, instance_type, arch, project):
    """The stack for a new desktop when neither --stack nor edh.softwareStackId names one.

    Among the stacks EDH lets this user launch, only those that fit the request count: the instance type is in
    the stack's profile, the architecture matches, and the project (when one is set) may use the stack. The
    one stack that fits wins. Otherwise the one PAI GPU stack wins (``pai-*``, Ubuntu 24.04 x86_64, not an
    image-test candidate); with several, the command lists them and asks for --stack. Without a PAI GPU stack,
    EDH's default Ubuntu 24.04 x86_64 stack is the self-service default. The CLI never guesses between images.
    """
    def fits(s):
        allowed = s["allowed_instance_types"].get(s["arch"]) or []
        return ((not allowed or instance_type in allowed) and (not arch or not s["arch"] or s["arch"] == arch)
                and (not project or not s["projects"] or project in s["projects"]))

    def label(s):
        return f"{s['name']} (id {s['id']})"

    usable = [s for s in catalog if fits(s)]
    if len(usable) == 1:
        return usable[0]
    pai = [s for s in usable if is_pai_gpu_stack(s)]
    if len(pai) == 1:
        return pai[0]
    if len(pai) > 1:
        raise Exit(EXIT_USAGE, f"{len(pai)} PAI GPU stacks fit this desktop; choose one with --stack",
                   hint="PAI GPU stacks: " + "; ".join(sorted(label(s) for s in pai))
                        + ". Set a default once with `pai config set edh.softwareStackId <id>`.")
    edh_ubuntu = [s for s in usable if is_edh_ubuntu_stack(s)]
    if len(edh_ubuntu) == 1:
        return edh_ubuntu[0]
    if not usable:
        names = sorted(label(s) for s in catalog)
        raise Exit(EXIT_NOT_FOUND, f"none of the software stacks you may use allows {instance_type}"
                   + (f" in project {project}" if project else ""),
                   hint=("Stacks you can use: " + "; ".join(names) + ". Pass --stack and a matching --instance-type.")
                   if names else "Ask an EDH administrator to add you to the PAI desktop project (one-time setup step OP-C4.1).")
    raise Exit(EXIT_USAGE, f"{len(usable)} software stacks fit this desktop; choose one with --stack",
               hint="Candidates: " + "; ".join(sorted(label(s) for s in usable))
                    + ". Set a default once with `pai config set edh.softwareStackId <id>`.")


# ---------------------------------------------------------------------------
# Projection (allow-list: credentials in EDH's records never reach the output)
# ---------------------------------------------------------------------------

DESKTOP_FIELDS = (
    ("name", "session_name"), ("uuid", "session_uuid"), ("state", "session_state"),
    ("instance_type", "instance_type"), ("instance_id", "instance_id"),
    ("private_ip", "instance_private_ip"), ("private_dns", "instance_private_dns"),
    ("os_family", "os_family"), ("base_os", "instance_base_os"), ("project", "session_project"),
    ("stack_id", "software_stack_id"), ("session_type", "session_type"),
    ("created_at", "created_on"), ("state_changed_at", "session_state_latest_change_time"),
    ("last_event", "last_event_type"), ("ssm_ping", "ssm_ping_status"),
    ("support_hibernation", "support_hibernation"), ("sharing_enabled", "sharing_enabled"),
    ("share_scope", "share_scope"), ("active_grants_count", "active_grants_count"),
)
_SCALARS = (str, int, float, bool, type(None))


def project_desktop(raw, record=None, settings=None) -> dict:
    out = {}
    for key, source in DESKTOP_FIELDS:
        value = raw.get(source)
        if isinstance(value, _SCALARS):
            out[key] = value
    eta = raw.get("eta")
    if isinstance(eta, dict):
        out["eta"] = {k: v for k, v in eta.items()
                      if isinstance(k, str) and re.fullmatch(r"[a-z_]{1,40}", k) and isinstance(v, (int, float, str))}
    schedule = describe_schedule(parse_schedule(raw.get("schedule")), settings)
    out["schedule"] = schedule
    if record and record.get("availability") == "reserved":
        out["availability"] = "reserved"
        out["reserved"] = {k: record.get(k) for k in ("capacity_reservation_id", "instance_type", "ends_at")}
    elif schedule["preset"] in ("workday", "on-demand"):
        out["availability"] = schedule["preset"]
    else:
        out["availability"] = "custom"
    return out


def ref(raw) -> dict:
    return {"name": raw.get("session_name"), "uuid": raw.get("session_uuid")}


def table(headers, rows):
    widths = [len(h) for h in headers]
    for row in rows:
        widths = [max(w, len(str(c))) for w, c in zip(widths, row)]
    fmt = "  ".join(f"{{:<{w}}}" for w in widths)
    return [fmt.format(*headers).rstrip()] + [fmt.format(*[str(c) for c in row]).rstrip() for row in rows]


def describe_lines(view) -> list:
    lines = [f"{view.get('name')}  ({view.get('uuid')})"]
    for key in ("state", "instance_type", "availability", "project", "os_family", "base_os", "session_type",
                "private_ip", "private_dns", "instance_id", "ssm_ping", "created_at", "state_changed_at",
                "sharing_enabled", "active_grants_count"):
        if view.get(key) not in (None, ""):
            lines.append(f"  {key:<20} {view[key]}")
    lines.append(f"  {'schedule':<20} {schedule_label(view.get('schedule') or {})}")
    reserved = view.get("reserved")
    if reserved:
        lines.append(f"  {'reservation':<20} {reserved.get('capacity_reservation_id')} (ends {reserved.get('ends_at')})")
    return lines


# ---------------------------------------------------------------------------
# Waiting
# ---------------------------------------------------------------------------

def wait_for(run, raw, target, timeout, interval):
    """Poll session_state (never the list) until target; follows a successor session."""
    uuid, name = raw.get("session_uuid"), raw.get("session_name")
    started = _now()
    seen_starting, last = False, None
    while True:
        entry = live_state(run, uuid)
        successor = entry.get("current_session_uuid")
        if successor and successor != uuid:
            run.note(f"{name}: EDH replaced the session; following {successor}")
            uuid = successor
        state = entry.get("state")
        if state != last:
            run.note(f"{name}: {state or 'gone'}")
            last = state
        waited = int(_now() - started)
        if state == target:
            return state, waited, uuid
        if not state:
            raise Exit(EXIT_NOT_FOUND, f"desktop {name} no longer exists", data={"desktop": ref(raw)})
        if state == "error":
            raise Exit(EXIT_EDH, f"desktop {name} is in state error",
                       hint="Open the desktop's details in the EDH portal, or delete and re-create it.",
                       data={"desktop": ref(raw), "state": state, "waited_seconds": waited})
        if target == "running" and state in ("pending", "placing"):
            seen_starting = True
        if target == "running" and state == "stopped" and seen_starting:
            raise Exit(EXIT_EDH, f"desktop {name} went back to stopped while starting; AWS capacity may be short",
                       hint=f"Retry later, or run `pai edh desktop start {name}` to use the capacity fallback.",
                       data={"desktop": ref(raw), "state": state, "waited_seconds": waited})
        if waited >= timeout:
            raise Exit(EXIT_TIMEOUT, f"timed out after {waited}s waiting for {name} to be {target} (now {state})",
                       data={"desktop": ref(raw), "state": state, "waited_seconds": waited})
        _sleep(max(1, min(interval, timeout - waited)))


def poll_interval(run, text) -> int:
    seconds = parse_duration(text, "--interval")
    if seconds < MIN_POLL_SECONDS:
        run.warn(f"--interval raised to {MIN_POLL_SECONDS}s to keep the load on EDH low")
        seconds = MIN_POLL_SECONDS
    return seconds


# ---------------------------------------------------------------------------
# The command group
# ---------------------------------------------------------------------------

@click.group(name="desktop")
def desktop():
    """GPU desktops: create, connect, schedule, start, stop, resize, delete.

    \b
    Availability options (create --availability):
      workday    default; Mon-Fri window in cluster time, idle stop after it
      on-demand  starts only when you ask; EDH stops it once idle
      reserved   launched into the team's capacity reservation (edh.reserved)
    """


def register(group: click.Group) -> None:
    """Register `desktop` on the `pai edh` group."""
    group.add_command(desktop)


@desktop.command(name="list")
@click.option("--inactive", is_flag=True, help="Show deleted desktops (the newest 50) instead.")
@json_option
@click.pass_context
def list_cmd(ctx, inactive, as_json):
    """List your desktops."""
    run = Run(ctx, "desktop.list", as_json)

    def body():
        desktops = list_desktops(run, active=not inactive)
        records = DesktopRecords(run.settings)
        recorded = records.load()
        if not inactive:
            try:
                records.prune(set(desktops))
            except OSError:
                pass
        items = sorted(desktops.values(), key=lambda d: str(d.get("created_on") or ""), reverse=inactive)
        if inactive:
            items = items[:50]
        views = [project_desktop(d, recorded.get(d.get("session_uuid")), run.settings) for d in items]
        for view in views:
            if view["schedule"]["preset"] == "always":
                run.warn(f"{view['name']} runs around the clock (schedule 'always'); "
                         f"`pai edh desktop schedule {view['name']} on-demand` stops that")
        if not views:
            return {"desktops": []}, ["No deleted desktops." if inactive else
                                      "No desktops yet. Create one: pai edh desktop create --name isaac01"]
        rows = [(v.get("name"), v.get("state"), v.get("instance_type"), v.get("availability"),
                 schedule_label(v["schedule"]), v.get("project"), str(v.get("created_at") or "")[:16])
                for v in views]
        return {"desktops": views}, table(
            ("NAME", "STATE", "TYPE", "AVAILABILITY", "SCHEDULE", "PROJECT", "CREATED"), rows)

    run.execute(body)


@desktop.command(name="show")
@click.argument("name", required=False)
@uuid_option
@json_option
@click.pass_context
def show_cmd(ctx, name, uuid, as_json):
    """Show one desktop with its live state."""
    run = Run(ctx, "desktop.show", as_json)

    def body():
        raw = resolve_desktop(run, name, uuid)
        live = live_state(run, raw["session_uuid"])
        view = project_desktop(raw, DesktopRecords(run.settings).get(raw["session_uuid"]), run.settings)
        if live.get("state"):
            view["state"] = live["state"]
        if live.get("ssm_ping"):
            view["ssm_ping"] = live["ssm_ping"]
        label = view["name"]
        steps = {
            "running": [f"pai edh desktop connect {label}", f"pai edh desktop stop {label}"],
            "stopped": [f"pai edh desktop start {label} --wait"],
        }.get(view.get("state"), [f"pai edh desktop wait {label}"])
        view["next_steps"] = steps
        return view, describe_lines(view) + ["", "Next: " + " | ".join(steps)]

    run.execute(body)


@desktop.command(name="wait")
@click.argument("name", required=False)
@uuid_option
@click.option("--state", "target", type=click.Choice(["running", "stopped"]), default="running", show_default=True)
@click.option("--timeout", default="30m", show_default=True, help="Give up after this long (90s, 30m, 2h).")
@click.option("--interval", default="30s", show_default=True, help="Time between checks, at least 15s.")
@json_option
@click.pass_context
def wait_cmd(ctx, name, uuid, target, timeout, interval, as_json):
    """Wait until a desktop is running (or stopped)."""
    run = Run(ctx, "desktop.wait", as_json)

    def body():
        seconds = parse_duration(timeout, "--timeout")
        step = poll_interval(run, interval)
        raw = resolve_desktop(run, name, uuid)
        state, waited, current = wait_for(run, raw, target, seconds, step)
        data = {"desktop": {"name": raw.get("session_name"), "uuid": current}, "state": state,
                "waited_seconds": waited}
        return data, [f"{raw.get('session_name')} is {state} (waited {waited}s)"]

    run.execute(body)


# ---------------------------------------------------------------------------
# create
# ---------------------------------------------------------------------------

@desktop.command(name="create")
@click.argument("name_arg", metavar="[NAME]", required=False)
@click.option("--name", "name_opt", default=None, help="Desktop name: 1-32 letters or digits.")
@click.option("--availability", type=click.Choice(AVAILABILITY), default=None,
              help="workday (default), on-demand or reserved.")
@click.option("--instance-type", default=None, help="EC2 instance type (default edh.instanceType).")
@click.option("--stack", default=None,
              help="Software stack id or exact name (default: edh.softwareStackId, else the one stack you may "
                   "use for the instance type, else the one PAI GPU stack, else EDH's default Ubuntu 24.04 "
                   "x86_64 stack).")
@click.option("--disk", type=click.IntRange(1, 16384), default=None,
              help="Root volume in GiB, from the stack's size up to the profile's maximum.")
@click.option("--project", default=None, help="EDH project the desktop is billed to (default edh.project).")
@click.option("--window", default=None, help="Workday window HH:MM-HH:MM in cluster time.")
@click.option("--if-not-exists", is_flag=True, help="Return your existing desktop with this name instead of failing.")
@click.option("--wait", "wait_flag", is_flag=True, help="Wait until the desktop is running.")
@click.option("--timeout", default="30m", show_default=True, help="Limit for --wait.")
@click.option("--install", "install_flag", is_flag=True,
              help="Then install the PAI software (SSM Run Command, your own AWS identity): waits for the desktop "
                   "and EDH's own setup first. --disk defaults to edh.desktopInstallDiskGb (200 GiB).")
@click.option("--addons", default=None, metavar="LIST", help="With --install: add-ons after the setup (ros2,docker,...).")
@click.option("--smoke", is_flag=True, help="With --install: also run the smoke test (needs --accept-eula).")
@click.option("--accept-eula", is_flag=True,
              help="With --install --smoke: accept NVIDIA's Omniverse licence for the smoke test's process only.")
@yes_option
@json_option
@click.pass_context
def create_cmd(ctx, name_arg, name_opt, availability, instance_type, stack, disk, project, window,
               if_not_exists, wait_flag, timeout, install_flag, addons, smoke, accept_eula, yes, as_json):
    """Create a GPU desktop.

    \b
    Examples:
      pai edh desktop create --name isaac01
      pai edh desktop create --name isaac02 --availability on-demand --instance-type g6e.8xlarge
      pai edh desktop create --name isaac03 --availability reserved
      pai edh desktop create --name isaac04 --install
    """
    run = Run(ctx, "desktop.create", as_json)
    run.execute(lambda: _create(run, name_arg, name_opt, availability, instance_type, stack, disk, project,
                                window, if_not_exists, wait_flag, timeout, yes,
                                install=(install_flag, addons, smoke, accept_eula)))


def _create(run, name_arg, name_opt, availability, instance_type, stack, disk, project, window,
            if_not_exists, wait_flag, timeout, yes, install=(False, None, False, False)):
    settings = run.settings
    install_flag, addons, smoke, accept_eula = install
    if not install_flag and (addons is not None or smoke or accept_eula):
        raise Exit(EXIT_USAGE, "--addons, --smoke and --accept-eula need --install")

    # 1. Name: EDH strips everything but letters and digits; refuse names it would change.
    if name_arg and name_opt and name_arg != name_opt:
        raise Exit(EXIT_USAGE, f"two different names given: {name_arg!r} and --name {name_opt!r}")
    name = name_opt or name_arg
    if not name:
        raise Exit(EXIT_USAGE, "give the desktop a name: --name NAME (1-32 letters or digits)")
    if not NAME_RE.fullmatch(name):
        suggestion = re.sub(r"[^A-Za-z0-9]", "", name[:32])[:32]
        raise Exit(EXIT_USAGE, f"desktop name {name!r} must be 1-32 letters or digits",
                   hint=f"EDH would store it as {suggestion!r}; use --name {suggestion}" if suggestion else None)
    wait_seconds = parse_duration(timeout, "--timeout") if wait_flag else 0
    installer = None
    if install_flag:  # refuse before anything is created when the installation could not start
        from pai.edh import cmd_install

        installer = cmd_install.CreateInstall.prepare(run, addons=addons, smoke=smoke, accept_eula=accept_eula)

    # 2. Availability option.
    option = availability or getattr(settings, "availability_default", None) or "workday"
    if option not in AVAILABILITY:
        raise Exit(EXIT_USAGE, f"edh.availabilityDefault {option!r} must be one of {', '.join(AVAILABILITY)}")
    if window and option != "workday":
        raise Exit(EXIT_USAGE, f"--window applies to workday desktops, not {option}")
    win = parse_window(window) if window else default_window(settings)
    reservation = {}
    if option == "reserved":
        reservation = reservation_settings(settings)
        keys = {"capacity_reservation_id": "edh.reserved.capacityReservationId",
                "subnet_id": "edh.reserved.subnetId"}
        missing = [label for key, label in keys.items() if not reservation.get(key)]
        if missing:
            raise Exit(EXIT_USAGE, "a reserved desktop needs " + " and ".join(missing) + " in config.json",
                       hint="The subnet must be a private subnet in the reservation's Availability Zone: EDH"
                            " cannot choose it for a reservation, and no token API maps subnets to zones.")
        if instance_type and reservation.get("instance_type") and instance_type != reservation["instance_type"]:
            raise Exit(EXIT_USAGE, f"the reservation holds {reservation['instance_type']}, not {instance_type}")
        instance_type = instance_type or reservation.get("instance_type")
        ends = parse_time(reservation.get("ends_at"))
        if ends is not None and ends <= datetime.now(timezone.utc):
            raise Exit(EXIT_USAGE, _availability.reservation_warning(reservation) or "the reservation has ended",
                       hint="Ask your PAI admin for a new reservation, or use --availability workday.")
    instance_type = instance_type or getattr(settings, "instance_type", None)
    if not instance_type:
        raise Exit(EXIT_USAGE, "no instance type: pass --instance-type or set edh.instanceType in config.json")

    # 3. Duplicates and EDH's per-user limit.
    before = list_desktops(run)
    same = [d for d in before.values() if d.get("session_name") == name]
    if same:
        if if_not_exists and len(same) == 1:
            raw = same[0]
            view = project_desktop(raw, DesktopRecords(settings).get(raw["session_uuid"]), settings)
            view["created"] = False
            lines = [f"{name} already exists ({raw.get('session_uuid')}, {raw.get('session_state')})"]
            if installer:
                lines.append(f"Install the PAI software on it: pai edh desktop install {name}")
            return view, lines
        raise Exit(EXIT_CONFLICT, f"you already have a desktop named {name!r}",
                   hint="Pick another name, or pass --if-not-exists to reuse it.")

    # 4. Stack, type, disk and project (EDH reports most of these only as HTTP 500).
    specs = instance_specs(run, [instance_type])
    spec = specs.get(instance_type, {})
    problem = single_gpu_problem(instance_type, spec)
    if problem:
        raise Exit(EXIT_USAGE, problem)
    wanted_stack = stack or getattr(settings, "software_stack_id", None)
    catalog = stack_catalog(run)
    chosen = None
    if wanted_stack in (None, ""):
        # Nothing configured: the stack follows from what EDH lets this user launch (see default_stack).
        if catalog is None:
            raise Exit(EXIT_USAGE, "no software stack: EDH did not list the stacks you may use, so pass --stack",
                       hint="Pass --stack with a numeric stack id (the EDH portal shows the stacks you may use "
                            "when you create a desktop there), or set it once with "
                            "`pai config set edh.softwareStackId <id>`.")
        chosen = default_stack(catalog, instance_type, spec.get("arch"), project or getattr(settings, "project", None))
        stack_id = chosen["id"]
        run.note(f"Software stack {chosen['name']} (id {stack_id}); --stack chooses another one.")
    elif catalog is not None:
        chosen = choose_stack(run, catalog, wanted_stack, spec.get("arch"))
        stack_id = chosen["id"]
    elif str(wanted_stack).strip().isdigit():
        stack_id = int(str(wanted_stack).strip())
    else:
        raise Exit(EXIT_USAGE, f"cannot resolve the stack name {wanted_stack!r} with this token",
                   hint="Pass --stack with a numeric stack id (the EDH portal shows the stacks you may use).")
    if installer and disk is None:
        disk = installer.disk_default(chosen)
    if chosen:
        allowed = chosen["allowed_instance_types"].get(chosen["arch"]) or []
        if allowed and instance_type not in allowed:
            close = sorted(t for t in allowed if t.split(".")[0] == instance_type.split(".")[0])
            raise Exit(EXIT_USAGE, f"{instance_type} is not allowed by stack {chosen['name']!r}",
                       hint=("Allowed in this family: " + ", ".join(close)) if close else None)
        if spec.get("arch") and chosen["arch"] and spec["arch"] != chosen["arch"]:
            raise Exit(EXIT_USAGE, f"{instance_type} is {spec['arch']} but stack {chosen['name']!r} is {chosen['arch']}")
        low, high = chosen["root_size_gb"], chosen["max_root_size_gb"]
        if disk is not None and low and disk < low:
            raise Exit(EXIT_USAGE, f"--disk {disk}: stack {chosen['name']!r} needs at least {low} GiB")
        if disk is not None and high and disk > high:
            raise Exit(EXIT_USAGE, f"--disk {disk}: the profile allows at most {high} GiB")
    project = project or getattr(settings, "project", None)
    if not project and chosen and len(chosen["projects"]) == 1:
        project = chosen["projects"][0]
    if not project:
        raise Exit(EXIT_USAGE, "no project: pass --project or set edh.project in config.json",
                   hint=("Projects of this stack: " + ", ".join(chosen["projects"])) if chosen else None)
    if chosen and chosen["projects"] and project not in chosen["projects"]:
        raise Exit(EXIT_USAGE, f"project {project!r} cannot use stack {chosen['name']!r}",
                   hint="Projects of this stack: " + ", ".join(chosen["projects"]))
    if chosen and not chosen["budget_linked"]:
        run.warn(f"stack {chosen['name']!r} is not linked to an AWS budget, so EDH applies no spending limit")
    os_family = (chosen or {}).get("os_family") or "linux"
    same_os = [d for d in before.values() if (d.get("os_family") or "linux") == os_family]
    if len(same_os) >= LINUX_DESKTOP_LIMIT:
        raise Exit(EXIT_CONFLICT, f"you already have {len(same_os)} {os_family} desktops, EDH's limit"
                   " (stopped desktops count too)", hint="Delete one you no longer need: pai edh desktop delete NAME")

    # 5. Confirm.
    if spec:
        gpu = f"{spec.get('gpu')} x {spec.get('gpu_name')}" if spec.get("gpu") else "no GPU"
        hardware = f" ({gpu}, {spec.get('vcpu', '?')} vCPU, {spec.get('mem_gib', '?')} GiB)"
    else:
        hardware = ""
    summary = [f"Create desktop {name}: {instance_type}{hardware}, stack {chosen['name'] if chosen else stack_id},"
               f" project {project}"]
    seat_view = None
    if option == "reserved":
        ends = parse_time(reservation.get("ends_at"))
        summary.append(f"Availability reserved: reservation {reservation['capacity_reservation_id']} in subnet "
                       f"{reservation['subnet_id']}" + (f", ends {ends:%Y-%m-%d %H:%M} UTC" if ends else "")
                       + "; EDH stops it once idle and the next start takes a free seat")
        warning = _availability.reservation_warning(reservation)
        if warning:
            run.warn(warning)
        seat_view, seat_line = reservation_seat_use(run, reservation["capacity_reservation_id"])
        summary.append(seat_line)
        run.note("The reservation is billed around the clock, used or not.")
    elif option == "workday":
        summary.append(f"Availability workday: Mon-Fri {_availability.format_window(win)} {cluster_tz(settings)}")
    else:
        summary.append("Availability on-demand: starts only when you ask, stops when idle")
    usd = _hourly_price(run, instance_type, spec.get("vcpu"))
    price_line = _pricing.describe(usd, option, win)
    if price_line:
        summary.append(price_line)
    for line in summary:
        run.note(line)
    run.confirm(f"Create {name}?", yes)

    # 6. Create (never retried: EDH has no idempotency key, so a retry would add a desktop).
    form = {
        "session_name": name, "instance_type": instance_type, "software_stack_id": str(stack_id),
        "project": project, "session_type": "console", "hibernate": "false", "tenancy": "default",
        "nested_virtualization": "false", "spot": "false", "subnet_id": "auto",
    }
    if disk is not None:
        form["disk_size"] = str(disk)
    if option == "reserved":
        form["capacity_reservation_id"] = reservation["capacity_reservation_id"]
        form["subnet_id"] = reservation["subnet_id"]
    outcome_unknown = False
    try:
        run.client.request("POST", P_CREATE, form=form)
    except EdhError as exc:
        if getattr(exc, "status", None):
            mapped = exit_from_edh(exc, stage="create")
            if is_capacity_error(exc):
                mapped.code = EXIT_EDH
                mapped.hint = ("AWS has no capacity for this type right now. Try again later or another type "
                               "from edh.fallbackInstanceTypes." if option != "reserved" else
                               "The reservation has no free seat (or does not match). Ask your PAI admin.")
            raise mapped
        outcome_unknown = True  # no reply: look the desktop up instead of posting again
        run.warn(f"no reply from EDH to the create request ({edh_message(exc)}); looking the desktop up")

    # 7. Find the new uuid (EDH's synchronous reply is only a sentence).
    raw = None
    for attempt in range(UUID_LOOKUP_ATTEMPTS):
        after = list_desktops(run)
        new = [d for u, d in after.items() if u not in before and d.get("session_name") == name]
        if new:
            raw = new[0]
            break
        if attempt + 1 < UUID_LOOKUP_ATTEMPTS:
            _sleep(UUID_LOOKUP_DELAY)
    if raw is None:
        raise Exit(EXIT_EDH, "create outcome unknown: the new desktop did not appear in your list"
                   if outcome_unknown else "EDH accepted the create but the desktop did not appear in your list",
                   hint="Run `pai edh desktop list` in a minute; do not create it again until you checked.",
                   stage="lookup")
    uuid = raw["session_uuid"]
    record = None
    if option == "reserved":
        record = {"availability": "reserved", "name": name,
                  "capacity_reservation_id": reservation["capacity_reservation_id"],
                  "subnet_id": reservation["subnet_id"], "instance_type": instance_type,
                  "ends_at": reservation.get("ends_at"),
                  "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
        try:
            DesktopRecords(settings).put(uuid, record)
        except OSError as exc:
            run.warn(f"could not record that {name} is reserved ({exc}); the capacity fallback will not know it")

    # 8. Schedule: send the option's schedule explicitly (EDH's default can differ per cluster).
    days = build_schedule(option, None if option == "on-demand" else win)
    view = project_desktop(raw, record, settings)
    try:
        run.client.request("PUT", P_SCHEDULE, form={"session_uuid": uuid, "schedule": json.dumps(days)})
    except EdhError as exc:
        failure = exit_from_edh(exc, stage="schedule", data={"desktop": view})
        failure.code = EXIT_EDH
        failure.message = f"desktop {name} was created, but setting its schedule failed: {failure.message}"
        failure.hint = (f"It keeps EDH's default schedule. Run `pai edh desktop schedule {name} "
                        f"{'workday' if option == 'workday' else 'on-demand'}`.")
        raise failure
    view["schedule"] = describe_schedule(days, settings)
    if option != "reserved":
        view["availability"] = option
    schedule_warnings(run, view["schedule"]["preset"], win if view["schedule"]["preset"] == "workday" else None)

    # 9. Wait (and install).
    lines = [f"Created {name} ({uuid}), {instance_type}, availability {view['availability']}"]
    if installer:
        view["created"] = True
        if seat_view is not None:
            view["reservation_seats"] = seat_view
        if usd is not None:
            view["price"] = usd.view()
        return installer.after_create(raw, view, lines)
    if wait_flag:
        state, waited, _ = wait_for(run, raw, "running", wait_seconds, DEFAULT_POLL_SECONDS)
        view["state"] = state
        lines.append(f"{name} is running after {waited}s")
    else:
        run.note("The first boot can take up to about 20 minutes.")
    view["created"] = True
    if seat_view is not None:
        view["reservation_seats"] = seat_view
    if usd is not None:
        view["price"] = usd.view()
    view["next_steps"] = [f"pai edh desktop wait {name}", f"pai edh desktop connect {name}"]
    lines.append("Next: " + " | ".join(view["next_steps"]))
    return view, lines


def _hourly_price(run, instance_type, vcpus=None):
    """The hourly On-Demand list price (``pai.edh.pricing.quote``: the AWS Price List API with your own AWS
    credentials, else EDH's pricing endpoint with your token), or None with a warning; the command continues."""
    if not instance_type:
        return None
    reasons = []
    found = _pricing.quote(instance_type, getattr(run.settings, "region", None), run.settings, client=run.client,
                           vcpus=vcpus, reasons=reasons)
    if found is None:
        run.warn(_pricing.unknown_warning(instance_type, reasons))
    return found


# ---------------------------------------------------------------------------
# start (with capacity fallback), stop, delete
# ---------------------------------------------------------------------------

@desktop.command(name="start")
@click.argument("name", required=False)
@uuid_option
@click.option("--wait", "wait_flag", is_flag=True, help="Wait until the desktop is running.")
@click.option("--timeout", default="30m", show_default=True, help="Limit for --wait.")
@click.option("--fallback/--no-fallback", default=True, show_default=True,
              help="On a capacity refusal, offer a resize to the next allowed type and retry once.")
@yes_option
@json_option
@click.pass_context
def start_cmd(ctx, name, uuid, wait_flag, timeout, fallback, yes, as_json):
    """Start a stopped desktop."""
    run = Run(ctx, "desktop.start", as_json)
    run.execute(lambda: _start(run, name, uuid, wait_flag, timeout, fallback, yes))


def _start(run, name, uuid, wait_flag, timeout, fallback, yes):
    wait_seconds = parse_duration(timeout, "--timeout") if wait_flag else 0
    raw = resolve_desktop(run, name, uuid)
    label, sid = raw.get("session_name"), raw["session_uuid"]
    state = live_state(run, sid).get("state") or raw.get("session_state")
    data = {"desktop": ref(raw), "action": "start", "previous_state": state,
            "instance_type": raw.get("instance_type")}
    if state == "running":
        return data, [f"{label} is already running"]
    if state in ("pending", "placing", "stopping", "interrupting"):
        raise Exit(EXIT_CONFLICT, f"{label} is {state}; it can be started once it is stopped",
                   hint=f"pai edh desktop wait {label} --state {'stopped' if state == 'stopping' else 'running'}",
                   data=data)
    if state != "stopped":
        raise Exit(EXIT_CONFLICT, f"{label} is {state}; EDH starts only stopped desktops", data=data)
    found = _hourly_price(run, raw.get("instance_type"))
    if found is not None:
        data["price"] = found.view()
    price = f", about ${found.usd:,.2f}/h" if found is not None else ""
    run.confirm(f"Start {label} ({raw.get('instance_type')}{price})?", yes)
    try:
        run.client.request("PUT", P_START, form={"session_uuid": sid})
    except EdhError as exc:
        if not is_capacity_error(exc):
            raise exit_from_edh(exc, stage="start", data=data)
        _capacity_fallback(run, raw, exc, data, fallback, yes)
    lines = [f"Starting {label} ({data['instance_type']})"]
    if wait_flag:
        current, waited, _ = wait_for(run, raw, "running", wait_seconds, DEFAULT_POLL_SECONDS)
        data["state"] = current
        lines.append(f"{label} is running after {waited}s")
    if preset_of(raw.get("schedule")) == "on-demand":
        run.note("On-demand: it stays up at least 2 h, then EDH stops it once idle.")
    return data, lines


def _capacity_fallback(run, raw, error, data, fallback, yes):
    """Resize to the next allowed type and retry the start once; never changes the Availability Zone."""
    label, sid, current = raw.get("session_name"), raw["session_uuid"], raw.get("instance_type")
    reason = edh_message(error)
    record = DesktopRecords(run.settings).get(sid)
    reserved = reserved_state(record, raw, run.settings)
    if reserved != "yes" and RESERVATION_REFUSAL_RE.search(reason):
        reserved = "yes"  # the refusal itself says that the instance targets a reservation
    if reserved != "yes":
        pinned = pinned_by_ec2(run, raw)  # another computer may have created it: ask EC2 when AWS can be used
        if pinned:
            reserved = "yes"
        elif pinned is False:
            reserved = "no"
    if reserved == "yes":
        ends = (record or {}).get("ends_at")
        raise Exit(EXIT_EDH, f"no capacity to start {label}: {reason}",
                   hint="This desktop is pinned to a capacity reservation: all seats may be in use"
                        + (f", or the reservation ended ({ends})" if ends else ", or the reservation ended")
                        + ". Reserved desktops are never resized.", data=data, stage="start")
    if reserved == "maybe":
        raise Exit(EXIT_EDH, f"no capacity to start {label}: {reason}",
                   hint=f"{label} has the reservation's instance type and may be pinned to it (this computer has "
                        "no record of it and AWS could not tell), so it is not resized automatically. If it is not "
                        f"reserved: pai edh desktop resize {label} --instance-type <type>", data=data, stage="start")
    if not fallback:
        raise Exit(EXIT_EDH, f"no capacity to start {label}: {reason}",
                   hint="Retry later, or drop --no-fallback to offer a resize.", data=data, stage="start")
    allowed = raw.get("allowed_instance_types")  # the desktop's profile list, as EDH's resize checks it
    allowed = [t for t in allowed if isinstance(t, str)] if isinstance(allowed, list) else None
    target = _availability.next_fallback_type(current, run.settings, allowed)
    if not target:
        raise Exit(EXIT_EDH, f"no capacity to start {label}: {reason}",
                   hint="Retry later. A resize fallback needs edh.fallbackInstanceTypes with a type the"
                        " desktop's profile allows.", data=data, stage="start")
    specs = instance_specs(run, [current, target])
    problem = single_gpu_problem(target, specs.get(target))
    if problem:
        raise Exit(EXIT_EDH, f"no capacity to start {label}: {reason}",
                   hint=f"The configured fallback is not usable: {problem}.", data=data, stage="start")
    grow = ""
    try:
        before, after = int(specs[current]["vcpu"]), int(specs[target]["vcpu"])
        if after > before:
            grow = f" It then uses {after} instead of {before} vCPUs of the account's GPU quota."
    except (KeyError, TypeError, ValueError):
        pass
    run.note(f"AWS has no {current} capacity for {label} right now in its Availability Zone.")
    run.confirm(f"Resize {label} from {current} to {target} and retry the start once? The zone stays the same."
                f"{grow}", yes)
    try:
        run.client.request("PUT", P_RESIZE, form={"session_uuid": sid, "instance_type": target})
    except EdhError as exc:
        raise exit_from_edh(exc, stage="resize", data=data)
    data.update(instance_type=target, resized_from=current)
    run.note(f"Resized {label} to {target}; retrying the start once.")
    try:
        run.client.request("PUT", P_START, form={"session_uuid": sid})
    except EdhError as exc:
        failure = exit_from_edh(exc, stage="start-after-resize", data=data)
        failure.code = EXIT_EDH
        failure.message = f"{label} is now {target}, but the start failed again: {failure.message}"
        failure.hint = (f"Retry later; to go back: pai edh desktop resize {label} --instance-type {current}")
        raise failure


@desktop.command(name="stop")
@click.argument("name", required=False)
@uuid_option
@click.option("--wait", "wait_flag", is_flag=True, help="Wait until the desktop is stopped.")
@click.option("--timeout", default="15m", show_default=True, help="Limit for --wait.")
@yes_option
@json_option
@click.pass_context
def stop_cmd(ctx, name, uuid, wait_flag, timeout, yes, as_json):
    """Stop a desktop (the disk and your files stay)."""
    run = Run(ctx, "desktop.stop", as_json)

    def body():
        wait_seconds = parse_duration(timeout, "--timeout") if wait_flag else 0
        raw = resolve_desktop(run, name, uuid)
        label, sid = raw.get("session_name"), raw["session_uuid"]
        state = live_state(run, sid).get("state") or raw.get("session_state")
        data = {"desktop": ref(raw), "action": "stop", "previous_state": state}
        if state in ("stopped", "stopping"):
            return data, [f"{label} is already {state}"]
        run.confirm(f"Stop {label}? Open applications in the desktop are closed.", yes)
        try:
            run.client.request("PUT", P_STOP, form={"session_uuid": sid})
        except EdhError as exc:
            raise exit_from_edh(exc, stage="stop", data=data)
        lines = [f"Stopping {label}"]
        preset = preset_of(raw.get("schedule"))
        if preset in ("workday", "always"):
            run.warn(f"{label} has a {preset} schedule: EDH starts it again inside the window after about 2 h;"
                     f" use `pai edh desktop schedule {label} on-demand` to keep it off")
        if wait_flag:
            current, waited, _ = wait_for(run, raw, "stopped", wait_seconds, DEFAULT_POLL_SECONDS)
            data["state"] = current
            lines.append(f"{label} is stopped after {waited}s")
        return data, lines

    run.execute(body)


@desktop.command(name="delete")
@click.argument("name", required=False)
@uuid_option
@yes_option
@json_option
@click.pass_context
def delete_cmd(ctx, name, uuid, yes, as_json):
    """Delete a desktop. Its root volume is deleted; your home directory stays."""
    run = Run(ctx, "desktop.delete", as_json)

    def body():
        raw = resolve_desktop(run, name, uuid)
        label, sid = raw.get("session_name"), raw["session_uuid"]
        records = DesktopRecords(run.settings)
        record = records.get(sid)
        data = {"desktop": ref(raw), "action": "delete", "previous_state": raw.get("session_state")}
        run.note(f"Deleting {label} ({raw.get('instance_type')}, {raw.get('session_state')}) deletes its root volume"
                 " and everything installed on it. Your home directory on the shared file system is kept.")
        if record:
            run.note("The capacity reservation stays and keeps billing until it ends.")
        run.confirm(f"Delete {label} permanently?", yes)
        try:
            run.client.request("DELETE", P_DELETE, form={"session_uuid": sid})
        except EdhError as exc:
            raise exit_from_edh(exc, stage="delete", data=data)
        try:
            records.remove(sid)
        except OSError:
            pass
        return data, [f"Deleting {label}"]

    run.execute(body)


# ---------------------------------------------------------------------------
# schedule, resize
# ---------------------------------------------------------------------------

@desktop.command(name="schedule")
@click.argument("name", required=False)
@click.argument("preset", required=False, type=click.Choice(["workday", "on-demand"]))
@uuid_option
@click.option("--window", default=None, help="Workday window HH:MM-HH:MM in cluster time (implies workday).")
@yes_option
@json_option
@click.pass_context
def schedule_cmd(ctx, name, preset, uuid, window, yes, as_json):
    """Show or set a desktop's schedule.

    \b
    pai edh desktop schedule NAME                         show it
    pai edh desktop schedule NAME workday                 Mon-Fri, edh.workdayWindow
    pai edh desktop schedule NAME --window 07:00-18:00    workday with this window
    pai edh desktop schedule NAME on-demand               never auto-start
    Windows are in cluster time (UTC unless edh.scheduleTimezone says otherwise).
    """
    run = Run(ctx, "desktop.schedule", as_json)

    def body():
        nonlocal name, preset
        if uuid and preset is None and name in ("workday", "on-demand"):
            name, preset = None, name  # `schedule --uuid U on-demand`
        if window and preset == "on-demand":
            raise Exit(EXIT_USAGE, "--window applies to workday, not on-demand")
        win = parse_window(window) if window else None
        target = preset or ("workday" if win else None)
        raw = resolve_desktop(run, name, uuid)
        label, sid = raw.get("session_name"), raw["session_uuid"]
        current = describe_schedule(parse_schedule(raw.get("schedule")), run.settings)
        if target is None:
            data = {"desktop": ref(raw), "schedule": current, "changed": False}
            lines = [f"{label}: {schedule_label(current)}"]
            if current["preset"] == "custom" and current.get("days"):
                lines += [f"  {d:<9} {hhmm(v['start'])}-{hhmm(v['stop'])}" for d, v in current["days"].items()]
            return data, lines
        win = win or default_window(run.settings)
        days = build_schedule(target, win if target == "workday" else None)
        new = describe_schedule(days, run.settings)
        data = {"desktop": ref(raw), "schedule": new, "previous": current, "changed": new != current}
        if not data["changed"]:
            return data, [f"{label} already has {schedule_label(new)}"]
        run.confirm(f"Set {label} to {schedule_label(new)} (was {schedule_label(current)})?", yes)
        try:
            run.client.request("PUT", P_SCHEDULE, form={"session_uuid": sid, "schedule": json.dumps(days)})
        except EdhError as exc:
            raise exit_from_edh(exc, stage="schedule", data=data)
        schedule_warnings(run, new["preset"], win if new["preset"] == "workday" else None)
        return data, [f"{label}: {schedule_label(new)}"]

    run.execute(body)


@desktop.command(name="resize")
@click.argument("name", required=False)
@uuid_option
@click.option("--instance-type", required=True, help="New instance type, allowed by the desktop's profile.")
@yes_option
@json_option
@click.pass_context
def resize_cmd(ctx, name, uuid, instance_type, yes, as_json):
    """Change the instance type of a stopped desktop (same Availability Zone)."""
    run = Run(ctx, "desktop.resize", as_json)

    def body():
        raw = resolve_desktop(run, name, uuid)
        label, sid, current = raw.get("session_name"), raw["session_uuid"], raw.get("instance_type")
        data = {"desktop": ref(raw), "action": "resize", "from": current, "to": instance_type}
        if instance_type == current:
            return data, [f"{label} is already {current}"]
        record = DesktopRecords(run.settings).get(sid)
        reserved = reserved_state(record, raw, run.settings)
        if reserved != "yes":
            pinned = pinned_by_ec2(run, raw)  # created on another computer? EC2 knows, when AWS can be used
            reserved = "yes" if pinned else ("no" if pinned is False else reserved)
        if reserved == "yes":
            raise Exit(EXIT_USAGE, f"{label} is a reserved desktop; a resize would make it unstartable",
                       hint="Delete it and create a new desktop with the type you need.", data=data)
        state = live_state(run, sid).get("state") or raw.get("session_state")
        if state != "stopped":
            raise Exit(EXIT_CONFLICT, f"{label} is {state}; EDH resizes only stopped desktops",
                       hint=f"pai edh desktop stop {label} --wait", data=data)
        allowed = raw.get("allowed_instance_types")
        if isinstance(allowed, list) and allowed and instance_type not in allowed:
            close = sorted(t for t in allowed if isinstance(t, str) and t.split(".")[0] == instance_type.split(".")[0])
            raise Exit(EXIT_USAGE, f"{instance_type} is not allowed by {label}'s profile",
                       hint=("Allowed in this family: " + ", ".join(close)) if close else None, data=data)
        specs = instance_specs(run, [current, instance_type])
        problem = single_gpu_problem(instance_type, specs.get(instance_type))
        if problem:
            raise Exit(EXIT_USAGE, problem, data=data)
        if reserved == "maybe":
            run.warn(f"{label} uses the reservation's instance type; if it was created in the reservation,"
                     " a resize makes it unstartable")
        run.confirm(f"Resize {label} from {current} to {instance_type}?", yes)
        try:
            run.client.request("PUT", P_RESIZE, form={"session_uuid": sid, "instance_type": instance_type})
        except EdhError as exc:
            raise exit_from_edh(exc, stage="resize", data=data)
        return data, [f"{label} is now {instance_type}; start it with: pai edh desktop start {label}"]

    run.execute(body)


# ---------------------------------------------------------------------------
# connect
# ---------------------------------------------------------------------------

def cache_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    return Path(base) / "pai" / "edh" / "dcv"


def private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name == "posix" and (path.stat().st_mode & 0o077):
        os.chmod(path, 0o700)
    return path


def sweep_stale(directory: Path, max_age=DCV_STALE_SECONDS) -> int:
    """Delete connection files that an earlier run could not remove."""
    removed = 0
    cutoff = time.time() - max_age
    for item in directory.glob("*.dcv"):
        try:
            if item.stat().st_mtime < cutoff:
                item.unlink()
                removed += 1
        except OSError:
            continue
    return removed


def harden_dcv(text: str, policy: str) -> str:
    """Validate EDH's .dcv file and raise its certificate policy; never lowers it."""
    if len(text.encode("utf-8")) > DCV_FILE_LIMIT:
        raise Exit(EXIT_EDH, "EDH returned an oversized connection file")
    if not text.lstrip().startswith("[version]") or "[connect]" not in text:
        raise Exit(EXIT_EDH, "EDH did not return a DCV connection file")
    lines = text.splitlines()
    index = next((i for i, line in enumerate(lines)
                  if line.strip().lower().startswith("certificatevalidationpolicy=")), None)
    current = lines[index].split("=", 1)[1].strip().lower() if index is not None else "ask-user"
    if current not in DCV_POLICIES:
        current = "ask-user"  # unknown values fall back to the DCV client's own default
    wanted = current if policy == "unchanged" else policy
    wanted = max(wanted, current, key=DCV_POLICIES.get)
    if index is not None:
        lines[index] = f"certificatevalidationpolicy={wanted}"
    else:
        at = next(i for i, line in enumerate(lines) if line.strip() == "[connect]")
        lines.insert(at + 1, f"certificatevalidationpolicy={wanted}")
    host = os.environ.get("PAI_EDH_DCV_HOST", "").strip()
    if host:
        if not re.fullmatch(r"[A-Za-z0-9.-]{1,253}", host):
            raise Exit(EXIT_USAGE, "PAI_EDH_DCV_HOST must be a DNS name")
        lines = [f"host={host}" if line.strip().lower().startswith("host=") else line for line in lines]
    return "\n".join(lines) + "\n"


def write_private_file(directory: Path, prefix: str, text: str) -> Path:
    """A new file only the caller can read (mkstemp: O_EXCL, mode 0600)."""
    fd, name = tempfile.mkstemp(prefix=f"{prefix}-", suffix=".dcv", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(name, 0o600)
    except BaseException:
        try:
            os.unlink(name)
        except OSError:
            pass
        raise
    return Path(name)


def viewer_argv(viewer, path: Path):
    """The client launcher: --viewer / PAI_EDH_DCV_VIEWER, else the OS handler. Never a shell."""
    if viewer:
        return shlex.split(viewer) + [str(path)]
    if sys.platform == "darwin":
        return ["open", str(path)]
    if os.name == "nt":
        return None  # os.startfile
    return ["xdg-open", str(path)]


def launch_viewer(argv, path: Path) -> None:
    if argv is None:
        os.startfile(str(path))  # type: ignore[attr-defined]  # Windows only
        return
    subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,  # noqa: S603 - argv list, no shell
                     stderr=subprocess.DEVNULL, close_fds=True)


def fetch_connection_file(run, uuid) -> str:
    """The desktop's .dcv file (text/plain). Never passes an owner: EDH takes it from the token."""
    body = run.client.request_text("GET", P_CONNECTION_FILE, params={"session_uuid": uuid})
    if not isinstance(body, str):
        raise Exit(EXIT_EDH, "EDH did not return a DCV connection file")
    return body


def handoff_seconds() -> int:
    try:
        value = int(os.environ.get("PAI_EDH_DCV_HANDOFF_SECONDS", DCV_HANDOFF_SECONDS))
    except ValueError:
        value = DCV_HANDOFF_SECONDS
    return max(1, min(value, 120))


@desktop.command(name="connect")
@click.argument("name", required=False)
@uuid_option
@click.option("--portal", is_flag=True, help="Print the portal URL instead (you sign in there; no file).")
@click.option("--viewer", envvar="PAI_EDH_DCV_VIEWER", default=None,
              help="Command that opens a .dcv file (default: the OS handler for .dcv files).")
@click.option("--cert-policy", type=click.Choice(["ask-user", "strict", "unchanged"]), default="ask-user",
              show_default=True,
              help="Gateway certificate check: ask-user shows it to you, strict needs a trusted certificate,"
                   " unchanged keeps EDH's value. Never weaker than what EDH wrote.")
@json_option
@click.pass_context
def connect_cmd(ctx, name, uuid, portal, viewer, cert_policy, as_json):
    """Open a running desktop in the native Amazon DCV client (or print the portal URL)."""
    run = Run(ctx, "desktop.connect", as_json)

    def body():
        if portal:
            endpoint = str(getattr(run.settings, "endpoint", "") or "").rstrip("/")
            if not endpoint.startswith("https://"):
                raise Exit(EXIT_USAGE, "no https portal URL is configured (edh.endpoint)")
            url = f"{endpoint}/virtual_desktops"
            return {"method": "portal", "url": url}, [url]
        raw = resolve_desktop(run, name, uuid)
        label, sid = raw.get("session_name"), raw["session_uuid"]
        state = live_state(run, sid).get("state") or raw.get("session_state")
        if state != "running":
            raise Exit(EXIT_CONFLICT, f"{label} is {state}; connect needs a running desktop",
                       hint=f"pai edh desktop start {label} --wait", data={"desktop": ref(raw), "state": state})
        directory = private_dir(cache_dir())
        sweep_stale(directory)
        text = harden_dcv(fetch_connection_file(run, sid), cert_policy)
        path = write_private_file(directory, label, text)
        previous = None
        try:
            try:
                previous = signal.signal(signal.SIGTERM, _raise_exit)
            except ValueError:  # not the main thread
                previous = None
            argv = viewer_argv(viewer, path)
            try:
                launch_viewer(argv, path)
            except OSError as exc:
                raise Exit(EXIT_USAGE, f"could not start the DCV client ({exc})",
                           hint="Install the Amazon DCV client, pass --viewer, or use --portal.")
            run.note(f"Opening {label} in the DCV client.")
            if "certificatevalidationpolicy=ask-user" in text:
                run.note("If the DCV client asks about the gateway certificate, this computer does not trust it, "
                         "and EDH publishes no reference fingerprint to compare it with. Prefer a gateway "
                         "certificate that your DCV client trusts (ask an EDH administrator) and --cert-policy "
                         "strict.")
            _sleep(handoff_seconds())
        finally:
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            if previous is not None:
                signal.signal(signal.SIGTERM, previous)
        return ({"desktop": ref(raw), "method": "native", "file_deleted": not path.exists()},
                [f"Opened {label} in the DCV client; the connection file was deleted."])

    run.execute(body)


def _raise_exit(signum, frame):  # pragma: no cover - exercised by signals only
    raise SystemExit(128 + signum)
