"""Meeting collaboration rules: agenda, polls, attendance and the guest waiting room."""
from __future__ import annotations

import csv
import hashlib
import io
import secrets
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.clock import utcnow
from app.models import Attendance, GuestAdmission, Poll

AGENDA_MAX_ITEMS = 30
NOTES_MAX = 20_000
POLL_OPTIONS = (2, 6)
POLL_QUESTION_MAX = 300
POLL_OPTION_MAX = 100
# The room pings every minute; someone silent for longer than this has gone (closed the tab).
ATTENDANCE_GONE_AFTER = timedelta(minutes=3)


# ------------------------------------------------------------------------------------- polls


def validate_poll(question: str, options: list[str]) -> tuple[str, list[str], str | None]:
    """Cleans a new poll; returns (question, options, error)."""
    question = " ".join(question.split())
    cleaned = [" ".join(o.split())[:POLL_OPTION_MAX] for o in options]
    cleaned = [o for o in cleaned if o]
    if not question or len(question) > POLL_QUESTION_MAX:
        return question, cleaned, f"The question must be 1 to {POLL_QUESTION_MAX} characters."
    if not POLL_OPTIONS[0] <= len(cleaned) <= POLL_OPTIONS[1]:
        return question, cleaned, f"A poll needs {POLL_OPTIONS[0]} to {POLL_OPTIONS[1]} answers."
    if len({o.casefold() for o in cleaned}) != len(cleaned):
        return question, cleaned, "Each answer must be different."
    return question, cleaned, None


def poll_view(poll: Poll, user_id: uuid.UUID, can_manage: bool) -> dict[str, object]:
    """What one person sees: results once they voted, once it closed, or always for the host."""
    counts = [0] * len(poll.options)
    mine: int | None = None
    for vote in poll.votes:
        if 0 <= vote.option_index < len(counts):
            counts[vote.option_index] += 1
        if vote.user_id == user_id:
            mine = vote.option_index
    show = can_manage or mine is not None or poll.status == "closed"
    return {
        "id": str(poll.id),
        "question": poll.question,
        "options": poll.options,
        "status": poll.status,
        "my_vote": mine,
        "counts": counts if show else None,
        "total": sum(counts) if show else None,
        "can_manage": can_manage,
    }


# -------------------------------------------------------------------------------- attendance


def record_join(db: AsyncSession, meeting_id: uuid.UUID, identity: str, *, user_id: uuid.UUID | None = None,
                guest_name: str | None = None) -> None:
    now = utcnow()
    db.add(Attendance(meeting_id=meeting_id, identity=identity, user_id=user_id, guest_name=guest_name,
                      joined_at=now, last_seen_at=now))


async def find_visit(db: AsyncSession, meeting_id: uuid.UUID, identity: str) -> Attendance | None:
    if not identity.isalnum() or len(identity) > 64:
        return None
    return (
        await db.execute(select(Attendance).where(Attendance.meeting_id == meeting_id, Attendance.identity == identity))
    ).scalar_one_or_none()


def touch(visit: Attendance, leaving: bool) -> None:
    now = utcnow()
    visit.last_seen_at = now
    if leaving:
        visit.left_at = now


@dataclass
class AttendanceRow:
    name: str
    kind: str  # "Staff" | "Guest"
    first_joined: datetime
    last_seen: datetime
    minutes: int
    visits: int


def attendance_summary(visits: list[Attendance]) -> list[AttendanceRow]:
    """One row per person: first join, last seen, and total minutes over all their visits."""
    people: dict[str, AttendanceRow] = {}
    for v in sorted(visits, key=lambda v: v.joined_at):
        end = v.left_at or v.last_seen_at
        minutes = max(0, int((end - v.joined_at).total_seconds() // 60))
        if v.user_id is not None:
            key, name, kind = f"user:{v.user_id}", (v.user.display_name if v.user else "Staff member"), "Staff"
        else:
            key, name, kind = f"guest:{(v.guest_name or 'Guest').casefold()}", v.guest_name or "Guest", "Guest"
        row = people.get(key)
        if row is None:
            people[key] = AttendanceRow(name, kind, v.joined_at, end, minutes, 1)
        else:
            row.last_seen = max(row.last_seen, end)
            row.minutes += minutes
            row.visits += 1
    return list(people.values())


def _safe_cell(value: str) -> str:
    """Spreadsheets run cells starting with = + - @ as formulas: neutralise them."""
    return "'" + value if value[:1] in ("=", "+", "-", "@", "\t", "\r") else value


def attendance_csv(rows: list[AttendanceRow], fmt: Callable[[datetime], str]) -> str:
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["Name", "Type", "First joined", "Last seen", "Minutes", "Visits"])
    for r in rows:
        writer.writerow([_safe_cell(r.name), r.kind, fmt(r.first_joined), fmt(r.last_seen), r.minutes, r.visits])
    return out.getvalue()


# ------------------------------------------------------------------------------ waiting room


def new_admission_key() -> tuple[str, str]:
    """(secret for the guest's browser, its hash for the database)."""
    key = secrets.token_urlsafe(24)
    return key, hash_admission_key(key)


def hash_admission_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


async def admission_for_key(db: AsyncSession, meeting_id: uuid.UUID, key: str) -> GuestAdmission | None:
    if not key or len(key) > 100:
        return None
    return (
        await db.execute(
            select(GuestAdmission).where(
                GuestAdmission.meeting_id == meeting_id, GuestAdmission.key_hash == hash_admission_key(key)
            )
        )
    ).scalar_one_or_none()


async def block_guest(db: AsyncSession, meeting_id: uuid.UUID, identity: str) -> None:
    """A removed guest's admission is turned into "denied", so their browser cannot get a new token."""
    rows = await db.execute(
        select(GuestAdmission).where(GuestAdmission.meeting_id == meeting_id, GuestAdmission.identity == identity)
    )
    for admission in rows.scalars().all():
        admission.status = "denied"
        admission.decided_at = utcnow()


def clean_guest_name(name: str) -> str:
    return " ".join((name or "").split())[:60] or "Guest"
