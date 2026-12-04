"""In-app notifications: the bell in the top bar (invitations, cancellations, transcripts), plus
an email copy when the server has email set up and the person has not turned emails off."""
from __future__ import annotations

import uuid
from collections.abc import Iterable

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.clock import utcnow
from app.models import Notification
from app.services import mailer

TEXT_MAX = 300
KEEP = 50  # newest notifications shown per person


def notify(
    db: AsyncSession, user_ids: Iterable[uuid.UUID], kind: str, text: str, link: str, *, calendar: str | None = None
) -> None:
    """Adds one notification per person (the caller commits). The email copy, with `calendar`
    (an .ics file) attached, is sent only after that commit."""
    people = list(dict.fromkeys(user_ids))  # each person once, order kept
    for user_id in people:
        db.add(Notification(user_id=user_id, kind=kind, text=text[:TEXT_MAX], link=link[:200]))
    mailer.queue(db, people, text, text[:TEXT_MAX], link[:200], calendar)


async def unread_count(db: AsyncSession, user_id: uuid.UUID) -> int:
    count = await db.execute(
        select(func.count()).select_from(Notification).where(Notification.user_id == user_id, Notification.read_at.is_(None))
    )
    return int(count.scalar_one())


async def latest(db: AsyncSession, user_id: uuid.UUID) -> list[Notification]:
    rows = await db.execute(
        select(Notification).where(Notification.user_id == user_id).order_by(Notification.created_at.desc()).limit(KEEP)
    )
    return list(rows.scalars().all())


async def mark_all_read(db: AsyncSession, user_id: uuid.UUID) -> None:
    await db.execute(
        update(Notification)
        .where(Notification.user_id == user_id, Notification.read_at.is_(None))
        .values(read_at=utcnow())
    )
