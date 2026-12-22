"""GPU desktop availability options and the capacity fallback order.

A stopped GPU instance gives its capacity back, so each desktop chooses how firmly it holds its GPU:

- ``workday`` (default): Monday to Friday inside the window (default 08:00-19:00 in EDH's schedule time zone,
  which is UTC unless an EDH administrator changed it), weekends off. EDH starts the desktop inside the window and
  does not stop it there for idleness; outside the window it stops when idle. EDH also restarts a desktop
  stopped by hand inside the window after its grace period. The CLI sends this schedule explicitly after
  create (``PUT /api/dcv/virtual_desktops/schedule``), because an EDH administrator can change EDH's default.
- ``on-demand``: ``0/0`` every day. Never started by EDH, stopped when idle. Every start can meet a
  capacity shortage.
- ``reserved``: created into a targeted capacity reservation with an explicit subnet in the reservation's
  Availability Zone (``edh.reserved``). The reservation guarantees the start, so the schedule is ``0/0`` and
  an idle desktop gives its seat back. EDH stores no reservation per desktop, so the CLI records it.

``always`` (``0/1440`` every day) is accepted too. ``1440/1440`` is never produced: EDH treats it as outside
the window, so such a desktop would flap.

Schedules use EDH's format: all seven days, each ``{"start": minutes, "stop": minutes}`` from 0 to 1440.
"""

from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Iterable, Mapping

from pai.edh.config import DEFAULT_WORKDAY_WINDOW, EdhConfigError, parse_window

DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
WORKDAYS = DAYS[:5]
OPTIONS = ("workday", "on-demand", "reserved")
PRESETS = OPTIONS + ("always",)
RESERVATION_WARN_DAYS = 7
_ALIASES = {
    "workday": "workday", "workday-hold": "workday", "workday_hold": "workday", "office": "workday",
    "on-demand": "on-demand", "on_demand": "on-demand", "ondemand": "on-demand",
    "reserved": "reserved", "always": "always",
}


def normalize_option(option: str | None) -> str:
    """Canonical option name; raises EdhConfigError for unknown names."""
    key = str(option or "").strip().lower()
    if key not in _ALIASES:
        raise EdhConfigError(f"unknown availability option {option!r}: choose workday, on-demand or reserved")
    return _ALIASES[key]


def _days(weekday: tuple, weekend: tuple) -> dict:
    return {day: {"start": (weekday if day in WORKDAYS else weekend)[0],
                  "stop": (weekday if day in WORKDAYS else weekend)[1]} for day in DAYS}


def schedule_for(option: str, window: Any = None) -> dict:
    """EDH schedule (seven days) for an availability option. ``window`` applies to ``workday`` only."""
    option = normalize_option(option)
    if option == "workday":
        start, stop = parse_window(window, DEFAULT_WORKDAY_WINDOW)
        return _days((start, stop), (0, 0))
    if option == "always":
        return _days((0, 1440), (0, 1440))
    return _days((0, 0), (0, 0))  # on-demand and reserved


def _pairs(schedule: Any) -> list | None:
    if isinstance(schedule, str):
        try:
            schedule = json.loads(schedule)
        except ValueError:
            return None
    if not isinstance(schedule, Mapping):
        return None
    try:
        return [(int(schedule[d]["start"]), int(schedule[d]["stop"])) for d in DAYS]
    except (KeyError, TypeError, ValueError):
        return None


def classify_schedule(schedule: Any) -> str:
    """``workday``, ``on-demand``, ``always`` or ``custom`` for an EDH schedule (dict or JSON string)."""
    pairs = _pairs(schedule)
    if pairs is None:
        return "custom"
    if all(p == (0, 0) for p in pairs):
        return "on-demand"
    if all(p == (0, 1440) for p in pairs):
        return "always"
    weekdays, weekend = pairs[:5], pairs[5:]
    if len(set(weekdays)) == 1 and weekdays[0][0] < weekdays[0][1] and all(p == (0, 0) for p in weekend):
        return "workday"
    return "custom"


def window_of(schedule: Any) -> tuple | None:
    """The Monday to Friday window of a ``workday`` schedule, else None."""
    if classify_schedule(schedule) != "workday":
        return None
    return _pairs(schedule)[0]


def format_window(window: Iterable[int]) -> str:
    start, stop = window
    return f"{start // 60:02d}:{start % 60:02d}-{stop // 60:02d}:{stop % 60:02d}"


def local_window_to_cluster(window: Any, tz: str, cluster_tz: str = "UTC", on_date: date | None = None) -> tuple:
    """Convert a window given in ``tz`` to EDH minutes in ``cluster_tz`` (on ``on_date``, default today).

    Refuses windows that cross midnight or move to another weekday in cluster time, which EDH cannot express.
    The result follows the UTC offset of that date; set the schedule again after a daylight-saving change.
    """
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    start, stop = parse_window(window)
    try:
        local, cluster = ZoneInfo(tz), ZoneInfo(cluster_tz)
    except (ZoneInfoNotFoundError, ValueError):
        raise EdhConfigError(f"unknown time zone {tz!r} or {cluster_tz!r}") from None
    day = on_date or datetime.now(local).date()
    begin = datetime.combine(day, time(start // 60, start % 60), tzinfo=local)
    end = begin + timedelta(minutes=stop - start)
    begin_c, end_c = begin.astimezone(cluster), end.astimezone(cluster)
    end_minutes = end_c.hour * 60 + end_c.minute
    if end_minutes == 0 and end_c.date() == begin_c.date() + timedelta(days=1):
        end_minutes = 1440
    elif end_c.date() != begin_c.date():
        end_minutes = -1
    if begin_c.date() != day or end_minutes < 0:
        raise EdhConfigError(
            f"the window {format_window((start, stop))} in {tz} becomes "
            f"{begin_c:%a %H:%M}-{end_c:%a %H:%M} in {cluster_tz}: EDH schedules cannot cross midnight or move "
            "to another day; choose a window inside one cluster day")
    return (begin_c.hour * 60 + begin_c.minute, end_minutes)


def _allowed_set(allowed: Any) -> set | None:
    if allowed is None:
        return None
    if isinstance(allowed, Mapping):  # EDH profiles list allowed types per architecture
        return {str(t) for values in allowed.values() for t in (values or ())}
    return {str(t) for t in allowed}


def next_fallback_type(current: str, settings: Any, allowed: Any, *, reserved: bool = False) -> str | None:
    """Next GPU type to resize a stopped desktop to after a capacity refusal, or None.

    The order is ``edh.instanceType`` followed by ``edh.fallbackInstanceTypes``; the result must also be in
    ``allowed`` (the profile's allowed types; None means no profile constraint). Reserved desktops get None:
    a resized desktop would no longer match its reservation.
    """
    if reserved:
        return None
    fallbacks = [t for t in getattr(settings, "fallback_instance_types", ()) or () if t]
    order = []
    for item in [getattr(settings, "instance_type", None), *fallbacks]:
        if item and item not in order:
            order.append(item)
    candidates = order[order.index(current) + 1:] if current in order else fallbacks
    allowed_types = _allowed_set(allowed)
    for candidate in candidates:
        if candidate == current or "metal" in candidate:
            continue
        if allowed_types is None or candidate in allowed_types:
            return candidate
    return None


def reservation_warning(reserved_or_settings: Any, now: datetime | None = None,
                        warn_days: int = RESERVATION_WARN_DAYS) -> str | None:
    """Warning text when the reservation in ``edh.reserved`` has ended or ends within ``warn_days``."""
    from pai.edh.credentials import format_time, parse_time

    reserved = getattr(reserved_or_settings, "reserved", reserved_or_settings)
    if not isinstance(reserved, Mapping):
        return None
    try:
        ends = parse_time(reserved.get("ends_at"))
    except ValueError:
        return f"edh.reserved.endsAt {reserved.get('ends_at')!r} is not an ISO 8601 time"
    if ends is None:
        return None
    now = now or datetime.now(timezone.utc)
    rid = reserved.get("capacity_reservation_id") or "the capacity reservation"
    left = ends - now
    if left <= timedelta(0):
        return (f"{rid} ended at {format_time(ends)}: stopped reserved desktops cannot start until the PAI "
                "administrator extends the reservation or the desktops move off it; re-creating them also works")
    if left <= timedelta(days=warn_days):
        days = max(1, int(left.total_seconds() // 86400))
        return (f"{rid} ends at {format_time(ends)} (in {days} day{'s' if days != 1 else ''}): after that, "
                "stopped reserved desktops cannot start unless the PAI administrator extends it")
    return None
