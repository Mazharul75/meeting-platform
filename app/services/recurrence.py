"""Recurring meetings: the dates of every meeting in a series.

Times repeat in the meeting's own time zone (a 10:00 meeting stays at 10:00 local time even if
the zone changes its clocks), and a monthly meeting on the 31st falls on the last day of shorter
months.
"""
from __future__ import annotations

import calendar
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

REPEATS = {
    "none": "Does not repeat",
    "daily": "Every day",
    "weekdays": "Every weekday (Sunday to Thursday)",
    "weekly": "Every week",
    "biweekly": "Every 2 weeks",
    "monthly": "Every month",
}
MIN_COUNT, MAX_COUNT = 2, 12
# Bangladesh works Sunday to Thursday; Friday and Saturday are the weekend.
_WORKDAYS = {6, 0, 1, 2, 3}  # Python weekday(): Monday=0 ... Sunday=6


def _add_months(local: datetime, months: int) -> datetime:
    month_index = local.month - 1 + months
    year, month = local.year + month_index // 12, month_index % 12 + 1
    day = min(local.day, calendar.monthrange(year, month)[1])
    return local.replace(year=year, month=month, day=day)


def occurrences(start_utc: datetime, end_utc: datetime, tz: str, repeat: str, count: int) -> list[tuple[datetime, datetime]]:
    """(start, end) in UTC for each meeting of the series, the first one included."""
    if repeat == "none":
        return [(start_utc, end_utc)]
    if repeat not in REPEATS:
        raise ValueError(f"unknown repeat: {repeat}")
    duration = end_utc - start_utc
    zone = ZoneInfo(tz)
    first = start_utc.astimezone(zone).replace(tzinfo=None)  # local wall-clock time
    dates: list[datetime] = []
    step = 0
    while len(dates) < count:
        if repeat == "monthly":
            local = _add_months(first, step)
        else:
            days = {"daily": 1, "weekdays": 1, "weekly": 7, "biweekly": 14}[repeat] * step
            local = first + timedelta(days=days)
        step += 1
        if repeat == "weekdays" and local.weekday() not in _WORKDAYS:
            continue
        dates.append(local)
    result = []
    for local in dates:
        start = local.replace(tzinfo=zone).astimezone(UTC)
        result.append((start, start + duration))
    return result
