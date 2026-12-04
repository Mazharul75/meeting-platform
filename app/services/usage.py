"""Usage numbers for administrators: how much the platform is used, by whom, and when.

Everything is computed from tables the app already has (meetings, attendance, recordings), so
there is no tracking beyond what the meeting features already record. The numbers are summed in
Python: a company this size has at most a few thousand rows per year.
"""
from __future__ import annotations

import csv
import io
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.clock import utcnow
from app.models import Attendance, Meeting, Recording, User

PERIODS = (30, 90, 365)
MAX_WEEKS = 13
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


@dataclass
class Week:
    start: date
    meetings: int = 0
    hours: float = 0.0


@dataclass
class Usage:
    days: int
    since: datetime
    meetings_held: int = 0
    meeting_hours: float = 0.0
    people_hours: float = 0.0  # time spent in meetings, summed over everyone who joined
    recordings: int = 0
    recorded_hours: float = 0.0
    transcripts: int = 0
    active_people: int = 0
    staff_total: int = 0
    guest_visits: int = 0
    avg_attendees: float = 0.0
    busiest_day: str = ""
    weeks: list[Week] = field(default_factory=list)
    top_hosts: list[tuple[str, int, float]] = field(default_factory=list)  # name, meetings, hours
    top_people: list[tuple[str, int, float]] = field(default_factory=list)  # name, meetings joined, hours


@dataclass
class _Person:
    name: str
    meetings: set[object] = field(default_factory=set)
    hours: float = 0.0


def _meeting_end(m: Meeting, now: datetime) -> datetime | None:
    if m.started_at is None:
        return None
    if m.ended_at is not None:
        return m.ended_at
    planned = m.started_at + max(timedelta(0), m.scheduled_end - m.scheduled_start)
    return min(now, planned)


def _hours(start: datetime, end: datetime | None) -> float:
    return max(0.0, (end - start).total_seconds() / 3600) if end else 0.0


def week_start(day: date) -> date:
    return day - timedelta(days=day.weekday())


async def compute(db: AsyncSession, days: int, tz_name: str, now: datetime | None = None) -> Usage:
    now = now or utcnow()
    tz = ZoneInfo(tz_name)
    since = now - timedelta(days=days)
    usage = Usage(days=days, since=since)

    meetings = (
        await db.execute(select(Meeting).where(Meeting.started_at.is_not(None), Meeting.started_at >= since))
    ).scalars().all()
    visits = (await db.execute(select(Attendance).where(Attendance.joined_at >= since))).scalars().all()
    recordings = (
        await db.execute(select(Recording).where(Recording.created_at >= since, Recording.status != "deleted"))
    ).scalars().all()
    usage.staff_total = len((await db.execute(select(User.id).where(User.is_active.is_(True)))).all())

    # Weekly buckets, newest last, in the admin's time zone.
    this_week = week_start(now.astimezone(tz).date())
    count = min(MAX_WEEKS, max(1, (days + 6) // 7))
    weeks = {this_week - timedelta(weeks=i): Week(this_week - timedelta(weeks=i)) for i in reversed(range(count))}

    hosts: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0])
    weekday_counts: Counter[int] = Counter()
    for m in meetings:
        if m.started_at is None:  # filtered in the query; keeps the type checker sure
            continue
        hours = _hours(m.started_at, _meeting_end(m, now))
        usage.meetings_held += 1
        usage.meeting_hours += hours
        local_day = m.started_at.astimezone(tz).date()
        weekday_counts[local_day.weekday()] += 1
        bucket = weeks.get(week_start(local_day))
        if bucket is not None:
            bucket.meetings += 1
            bucket.hours += hours
        host = hosts[m.host.display_name if m.host else "Unknown"]
        host[0] += 1
        host[1] += hours

    people: dict[str, _Person] = {}
    per_meeting: dict[object, set[str]] = defaultdict(set)
    for v in visits:
        end = v.left_at or v.last_seen_at
        hours = _hours(v.joined_at, end)
        usage.people_hours += hours
        if v.user_id is None:
            usage.guest_visits += 1
            key = f"guest:{(v.guest_name or 'Guest').casefold()}"
        else:
            key = f"user:{v.user_id}"
            person = people.setdefault(key, _Person(v.user.display_name if v.user else "Staff member"))
            person.meetings.add(v.meeting_id)
            person.hours += hours
        per_meeting[v.meeting_id].add(key)

    usage.active_people = len(people)
    usage.avg_attendees = round(sum(len(p) for p in per_meeting.values()) / len(per_meeting), 1) if per_meeting else 0.0
    usage.recordings = len(recordings)
    usage.recorded_hours = sum(r.total_duration_ms for r in recordings) / 3_600_000
    usage.transcripts = sum(1 for r in recordings if r.transcript_status == "ready")
    if weekday_counts:
        usage.busiest_day = WEEKDAYS[max(weekday_counts, key=lambda d: (weekday_counts[d], -d))]
    usage.weeks = list(weeks.values())
    usage.top_hosts = sorted(((n, int(v[0]), v[1]) for n, v in hosts.items()), key=lambda r: (-r[1], -r[2], r[0]))[:5]
    usage.top_people = sorted(
        ((p.name, len(p.meetings), p.hours) for p in people.values()), key=lambda r: (-r[1], -r[2], r[0])
    )[:5]
    return usage


def chart(weeks: list[Week], width: int | None = None, height: int = 180) -> dict[str, object]:
    """Bar positions for the weekly chart, drawn as SVG attributes (no inline styles: strict CSP).
    The drawing is as wide as the number of weeks needs, so a short period stays readable on a phone."""
    width = width or max(360, 56 * len(weeks))
    top = max((w.meetings for w in weeks), default=0) or 1
    pad_bottom, pad_top = 28, 16
    slot = width / max(1, len(weeks))
    bar = max(6.0, slot * 0.6)
    bars = []
    for i, w in enumerate(weeks):
        h = (height - pad_bottom - pad_top) * w.meetings / top
        bars.append({
            "x": round(i * slot + (slot - bar) / 2, 1), "y": round(height - pad_bottom - h, 1),
            "w": round(bar, 1), "h": round(h, 1), "label": w.start.strftime("%d %b"),
            "lx": round(i * slot + slot / 2, 1), "count": w.meetings, "hours": round(w.hours, 1),
            "show_label": len(weeks) <= 7 or i % 2 == (len(weeks) - 1) % 2,
        })
    return {"width": width, "height": height, "bars": bars, "base": height - pad_bottom, "top": top}


def to_csv(usage: Usage) -> str:
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["Measure", "Value"])
    w.writerows([
        ["Period (days)", usage.days], ["Meetings held", usage.meetings_held],
        ["Meeting hours", round(usage.meeting_hours, 1)], ["People-hours in meetings", round(usage.people_hours, 1)],
        ["Staff who joined a meeting", usage.active_people], ["Active staff accounts", usage.staff_total],
        ["Guest visits", usage.guest_visits], ["Average people per meeting", usage.avg_attendees],
        ["Recordings", usage.recordings], ["Recorded hours", round(usage.recorded_hours, 1)],
        ["Transcripts ready", usage.transcripts], ["Busiest weekday", usage.busiest_day or "-"],
    ])
    w.writerow([])
    w.writerow(["Week starting", "Meetings", "Hours"])
    w.writerows([[wk.start.isoformat(), wk.meetings, round(wk.hours, 1)] for wk in usage.weeks])
    return out.getvalue()
