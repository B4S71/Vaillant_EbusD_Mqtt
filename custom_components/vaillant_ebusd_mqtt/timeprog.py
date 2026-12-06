"""Helpers to translate between ebusd timer JSON and slot lists.

ebusd represents a day's schedule as up to three windows in a flat dict::

    {"from": "06:00", "to": "21:00", "from_2": "-:-", "to_2": "-:-",
     "from_3": "-:-", "to_3": "-:-"}

with ``-:-`` marking an unused window.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, tzinfo

from .const import EMPTY, SLOT_SUFFIXES

Slot = tuple[str, str]


def slot_dt(day_date: date, hhmm: str, tz: tzinfo | None) -> datetime:
    """Build a timezone-aware datetime; ``24:00`` rolls over to next midnight."""
    hour, minute = (int(p) for p in hhmm.split(":"))
    if hour >= 24:
        base = datetime.combine(day_date + timedelta(days=1), time(0, 0))
    else:
        base = datetime.combine(day_date, time(hour, minute))
    return base.replace(tzinfo=tz)


def is_in_day_window(now: datetime, day_data: dict | None) -> bool | None:
    """Return True if ``now`` falls inside any comfort window of ``day_data``.

    Returns ``None`` when ``day_data`` has not been received yet so callers can
    distinguish an unloaded schedule from a schedule with no active windows.
    """
    if day_data is None:
        return None
    today = now.date()
    tz = now.tzinfo
    for start, end in slots_from_day(day_data):
        try:
            start_dt = slot_dt(today, start, tz)
            end_dt = slot_dt(today, end, tz)
        except ValueError:
            continue
        if start_dt <= now < end_dt:
            return True
    return False


def next_window_boundary(now: datetime, day_data: dict | None) -> datetime:
    """Return the next schedule transition timestamp strictly after ``now``.

    Always includes tomorrow's midnight so callers re-evaluate on weekday
    rollover even when today has no remaining windows.
    """
    today = now.date()
    tz = now.tzinfo
    candidates = [slot_dt(today + timedelta(days=1), "00:00", tz)]
    for start, end in slots_from_day(day_data):
        try:
            candidates.append(slot_dt(today, start, tz))
            candidates.append(slot_dt(today, end, tz))
        except ValueError:
            continue
    return min(dt for dt in candidates if dt > now)


def slots_from_day(day_data: dict | None) -> list[Slot]:
    """Return the active ``(from, to)`` windows for one day."""
    if not day_data:
        return []
    out: list[Slot] = []
    for suffix in SLOT_SUFFIXES:
        start = day_data.get(f"from{suffix}")
        end = day_data.get(f"to{suffix}")
        if start and end and start != EMPTY and end != EMPTY:
            out.append((start, end))
    return out


def payload_from_slots(slots: list[Slot]) -> dict:
    """Encode windows back into the 6-field ebusd timer payload."""
    payload: dict[str, str] = {}
    for i, suffix in enumerate(SLOT_SUFFIXES):
        if i < len(slots):
            payload[f"from{suffix}"] = slots[i][0]
            payload[f"to{suffix}"] = slots[i][1]
        else:
            payload[f"from{suffix}"] = EMPTY
            payload[f"to{suffix}"] = EMPTY
    return payload
