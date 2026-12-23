"""Scheduler for Aura — Nebius Edition (reminders + delegations).

Honest scope: schedules fire only while the Aura server process is
running (an in-process tick in app.py). If the server is off at the
due time, the job is marked ``missed`` on the next tick — or fired
late when the owner set ``fire_late``. Nothing here sends email,
publishes or pays:

- ``reminder`` jobs produce an event the UI shows (and speaks aloud
  when voice output is on).
- ``subagent`` jobs produce a pending approval card for a read-only
  subagent delegation at the due time. They never run work by
  themselves — the owner still approves, exactly like a chat
  delegation.

Times are wall-clock in the owner's IANA timezone (zoneinfo), so a
daily 08:54 stays 08:54 across DST changes.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

KINDS = ("reminder", "subagent")
REPEATS = ("once", "daily", "weekdays", "weekly", "interval")
MAX_TEXT_CHARS = 500
MIN_INTERVAL_MINUTES = 5
MAX_INTERVAL_MINUTES = 60 * 24 * 30


def _tz(name: str) -> ZoneInfo:
    try:
        return ZoneInfo((name or "UTC").strip() or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError(f"Unknown timezone: {name!r}. Use an IANA name like Europe/Berlin.")


def parse_hhmm(value: str) -> tuple[int, int]:
    """'HH:MM' -> (hour, minute), validated."""
    parts = (value or "").strip().split(":")
    if len(parts) != 2:
        raise ValueError("Time must be HH:MM, e.g. 08:54.")
    try:
        hour, minute = int(parts[0]), int(parts[1])
    except ValueError:
        raise ValueError("Time must be HH:MM, e.g. 08:54.")
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError("Time must be HH:MM within 00:00-23:59.")
    return hour, minute


def validate_spec(spec: Dict[str, Any]) -> Dict[str, Any]:
    """Normalise + validate a schedule spec; raises ValueError.

    Spec fields: kind, text, repeat, time (HH:MM, for daily/weekdays/
    weekly), weekday (0=Mon..6=Sun, weekly), run_at (ISO datetime,
    once), interval_minutes (interval), timezone, fire_late.
    """
    kind = (spec.get("kind") or "reminder").strip().lower()
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}.")
    text = (spec.get("text") or "").strip()[:MAX_TEXT_CHARS]
    if not text:
        raise ValueError("Schedule text must not be empty.")
    repeat = (spec.get("repeat") or "once").strip().lower()
    if repeat not in REPEATS:
        raise ValueError(f"repeat must be one of {REPEATS}.")
    tz_name = (spec.get("timezone") or "Europe/Berlin").strip() or "Europe/Berlin"
    _tz(tz_name)  # validate early, fail honestly

    clean: Dict[str, Any] = {
        "kind": kind,
        "text": text,
        "repeat": repeat,
        "timezone": tz_name,
        "fire_late": bool(spec.get("fire_late")),
        "time": None,
        "weekday": None,
        "run_at": None,
        "interval_minutes": None,
    }
    if repeat in ("daily", "weekdays", "weekly"):
        hour, minute = parse_hhmm(spec.get("time") or "")
        clean["time"] = f"{hour:02d}:{minute:02d}"
    if repeat == "weekly":
        try:
            weekday = int(spec.get("weekday"))
        except (TypeError, ValueError):
            raise ValueError("weekly schedules need weekday 0-6 (Mon-Sun).")
        if not 0 <= weekday <= 6:
            raise ValueError("weekday must be 0-6 (Mon-Sun).")
        clean["weekday"] = weekday
    if repeat == "once":
        raw = (spec.get("run_at") or "").strip()
        if not raw:
            raise ValueError("once schedules need run_at (ISO datetime).")
        try:
            moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            raise ValueError("run_at must be an ISO datetime, e.g. 2026-12-24T09:00:00+01:00.")
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=_tz(tz_name))
        clean["run_at"] = moment.astimezone(timezone.utc).isoformat()
    if repeat == "interval":
        try:
            minutes = int(spec.get("interval_minutes"))
        except (TypeError, ValueError):
            raise ValueError("interval schedules need interval_minutes.")
        if not MIN_INTERVAL_MINUTES <= minutes <= MAX_INTERVAL_MINUTES:
            raise ValueError(
                f"interval_minutes must be {MIN_INTERVAL_MINUTES}-{MAX_INTERVAL_MINUTES}."
            )
        clean["interval_minutes"] = minutes
    return clean


def next_run(spec: Dict[str, Any], after: datetime) -> Optional[datetime]:
    """Next fire time (aware, UTC) strictly after `after`, or None.

    `spec` is a validated spec (see validate_spec). For interval jobs
    the anchor is `after` itself, i.e. next = after + interval; the
    store anchors the first run at creation time.
    """
    if after.tzinfo is None:
        after = after.replace(tzinfo=timezone.utc)
    repeat = spec["repeat"]
    if repeat == "once":
        moment = datetime.fromisoformat(spec["run_at"])
        return moment if moment > after else None
    if repeat == "interval":
        return after + timedelta(minutes=int(spec["interval_minutes"]))

    tz = _tz(spec["timezone"])
    hour, minute = parse_hhmm(spec["time"])
    local_after = after.astimezone(tz)
    candidate = local_after.replace(hour=hour, minute=minute, second=0, microsecond=0)

    def _matches(day: datetime) -> bool:
        if repeat == "daily":
            return True
        if repeat == "weekdays":
            return day.weekday() < 5
        return day.weekday() == spec["weekday"]  # weekly

    # Walk forward day by day (max ~8 steps covers weekly + DST edges).
    for _ in range(9):
        if candidate > local_after and _matches(candidate):
            return candidate.astimezone(timezone.utc)
        candidate = (candidate + timedelta(days=1)).replace(
            hour=hour, minute=minute, second=0, microsecond=0
        )
    return None  # pragma: no cover - unreachable for valid specs


def describe(spec: Dict[str, Any]) -> str:
    """Short human description, e.g. 'daily 08:54 Europe/Berlin'."""
    repeat = spec["repeat"]
    if repeat == "once":
        return f"once at {spec['run_at']} ({spec['timezone']})"
    if repeat == "interval":
        return f"every {spec['interval_minutes']} min"
    if repeat == "weekly":
        days = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
        return f"weekly {days[spec['weekday']]} {spec['time']} {spec['timezone']}"
    return f"{repeat} {spec['time']} {spec['timezone']}"
