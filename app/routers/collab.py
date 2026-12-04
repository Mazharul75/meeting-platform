"""Meeting collaboration for staff: agenda, shared notes, polls, attendance, lock and the guest
waiting room. Guests reach only the waiting-room knock and their own attendance ping, in
routers/guests.py."""
from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.clock import utcnow
from app.db import get_db
from app.deps import current_user
from app.models import AgendaItem, Attendance, GuestAdmission, Meeting, Poll, PollVote, User
from app.security import permissions as perm
from app.security import ratelimit
from app.services import audit, collab
from app.templating import fmt_dt

router = APIRouter()


def _error(status: int, message: str) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


# -------------------------------------------------------------------------------- agenda


async def agenda_items(db: AsyncSession, meeting_id: uuid.UUID) -> list[AgendaItem]:
    rows = await db.execute(select(AgendaItem).where(AgendaItem.meeting_id == meeting_id).order_by(AgendaItem.position))
    return list(rows.scalars().all())


def _agenda_json(items: list[AgendaItem]) -> list[dict[str, object]]:
    return [{"id": str(i.id), "title": i.title, "minutes": i.minutes, "done": i.done} for i in items]


@router.post("/meetings/{meeting_id}/agenda", response_model=None)
async def agenda_add(
    request: Request,
    meeting_id: uuid.UUID,
    title: Annotated[str, Form(max_length=1000)] = "",
    minutes: Annotated[int, Form()] = 10,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    ratelimit.enforce(f"agenda:{user.id}", 120, 3600)
    meeting, _ = await perm.require_meeting_access(db, user, meeting_id, "edit_meeting")
    title = " ".join(title.split())[:200]
    items = await agenda_items(db, meeting.id)
    if title and 1 <= minutes <= 480 and len(items) < collab.AGENDA_MAX_ITEMS:
        position = (items[-1].position + 1) if items else 1
        db.add(AgendaItem(meeting_id=meeting.id, position=position, title=title, minutes=minutes))
        await db.commit()
    return RedirectResponse(f"/meetings/{meeting.id}#agenda", status_code=303)


@router.post("/meetings/{meeting_id}/agenda/{item_id}/delete", response_model=None)
async def agenda_delete(
    meeting_id: uuid.UUID,
    item_id: uuid.UUID,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    meeting, _ = await perm.require_meeting_access(db, user, meeting_id, "edit_meeting")
    item = await db.get(AgendaItem, item_id)
    if item is None or item.meeting_id != meeting.id:
        raise perm.not_found()
    await db.delete(item)
    await db.commit()
    return RedirectResponse(f"/meetings/{meeting.id}#agenda", status_code=303)


@router.get("/api/meetings/{meeting_id}/agenda", response_model=None)
async def agenda_list(
    meeting_id: uuid.UUID, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)
) -> Response:
    meeting, role = await perm.require_meeting_access(db, user, meeting_id, "view_meeting")
    return JSONResponse(
        {"items": _agenda_json(await agenda_items(db, meeting.id)), "can_edit": perm.is_allowed(role, "edit_meeting")}
    )


class DoneBody(BaseModel):
    done: bool


@router.post("/api/meetings/{meeting_id}/agenda/{item_id}/done", response_model=None)
async def agenda_done(
    meeting_id: uuid.UUID,
    item_id: uuid.UUID,
    body: DoneBody,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    meeting, _ = await perm.require_meeting_access(db, user, meeting_id, "edit_meeting")
    item = await db.get(AgendaItem, item_id)
    if item is None or item.meeting_id != meeting.id:
        raise perm.not_found()
    item.done = body.done
    await db.commit()
    return JSONResponse({"items": _agenda_json(await agenda_items(db, meeting.id))})


# --------------------------------------------------------------------------------- notes


async def _notes_json(db: AsyncSession, meeting: Meeting) -> dict[str, object]:
    editor = await db.get(User, meeting.notes_updated_by) if meeting.notes_updated_by else None
    return {
        "text": meeting.notes,
        "version": meeting.notes_updated_at.isoformat() if meeting.notes_updated_at else "",
        "updated_by": editor.display_name if editor else None,
    }


@router.get("/api/meetings/{meeting_id}/notes", response_model=None)
async def notes_get(
    meeting_id: uuid.UUID, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)
) -> Response:
    meeting, _ = await perm.require_meeting_access(db, user, meeting_id, "view_meeting")
    return JSONResponse(await _notes_json(db, meeting))


class NotesBody(BaseModel):
    text: str = Field(max_length=collab.NOTES_MAX)
    version: str = Field(default="", max_length=64)


@router.put("/api/meetings/{meeting_id}/notes", response_model=None)
async def notes_save(
    meeting_id: uuid.UUID,
    body: NotesBody,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Saves the shared notes. `version` is what the editor last loaded: if someone else saved
    in between, nothing is overwritten - the newer notes come back with 409."""
    ratelimit.enforce(f"notes:{user.id}", 240, 3600)
    meeting, _ = await perm.require_meeting_access(db, user, meeting_id, "view_meeting")
    current = meeting.notes_updated_at.isoformat() if meeting.notes_updated_at else ""
    if body.version != current:
        return JSONResponse({"error": "conflict", **await _notes_json(db, meeting)}, status_code=409)
    meeting.notes = body.text
    meeting.notes_updated_at = utcnow()
    meeting.notes_updated_by = user.id
    await db.commit()
    return JSONResponse(await _notes_json(db, meeting))


# --------------------------------------------------------------------------------- polls


async def _polls_json(db: AsyncSession, meeting_id: uuid.UUID, user: User, can_manage: bool) -> list[dict[str, object]]:
    rows = await db.execute(select(Poll).where(Poll.meeting_id == meeting_id).order_by(Poll.created_at.desc()))
    return [collab.poll_view(p, user.id, can_manage) for p in rows.scalars().all()]


@router.get("/api/meetings/{meeting_id}/polls", response_model=None)
async def polls_list(
    meeting_id: uuid.UUID, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)
) -> Response:
    ratelimit.enforce(f"polls_read:{user.id}", 600, 60)
    meeting, role = await perm.require_meeting_access(db, user, meeting_id, "view_meeting")
    can_manage = perm.is_allowed(role, "edit_meeting")
    return JSONResponse({"polls": await _polls_json(db, meeting.id, user, can_manage), "can_manage": can_manage})


class PollBody(BaseModel):
    question: str = Field(max_length=1000)
    options: list[str] = Field(max_length=10)


@router.post("/api/meetings/{meeting_id}/polls", response_model=None)
async def poll_create(
    request: Request,
    meeting_id: uuid.UUID,
    body: PollBody,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    ratelimit.enforce(f"poll_create:{user.id}", 60, 3600)
    meeting, _ = await perm.require_meeting_access(db, user, meeting_id, "edit_meeting")
    question, options, error = collab.validate_poll(body.question, body.options)
    if error:
        return _error(422, error)
    count = (await db.execute(select(func.count()).select_from(Poll).where(Poll.meeting_id == meeting.id))).scalar_one()
    if count >= 50:
        return _error(409, "This meeting already has 50 polls.")
    db.add(Poll(meeting_id=meeting.id, question=question, options=options, status="open", created_by=user.id))
    await audit.log(db, "poll.create", actor=user.id, target_type="meeting", target_id=meeting.id, request=request)
    await db.commit()
    return JSONResponse({"polls": await _polls_json(db, meeting.id, user, True)}, status_code=201)


class VoteBody(BaseModel):
    option: int = Field(ge=0, le=20)


async def _poll_in(db: AsyncSession, meeting: Meeting, poll_id: uuid.UUID) -> Poll:
    poll = await db.get(Poll, poll_id)
    if poll is None or poll.meeting_id != meeting.id:
        raise perm.not_found()
    return poll


@router.post("/api/meetings/{meeting_id}/polls/{poll_id}/vote", response_model=None)
async def poll_vote(
    meeting_id: uuid.UUID,
    poll_id: uuid.UUID,
    body: VoteBody,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """One vote per person; voting again changes the answer while the poll is open."""
    ratelimit.enforce(f"poll_vote:{user.id}", 120, 60)
    meeting, role = await perm.require_meeting_access(db, user, meeting_id, "view_meeting")
    poll = await _poll_in(db, meeting, poll_id)
    if poll.status != "open":
        return _error(409, "This poll is closed.")
    if body.option >= len(poll.options):
        return _error(422, "That answer does not exist.")
    existing = next((v for v in poll.votes if v.user_id == user.id), None)
    if existing is None:
        poll.votes.append(PollVote(user_id=user.id, option_index=body.option))
    else:
        existing.option_index = body.option
    await db.commit()
    await db.refresh(poll)
    return JSONResponse({"poll": collab.poll_view(poll, user.id, perm.is_allowed(role, "edit_meeting"))})


@router.post("/api/meetings/{meeting_id}/polls/{poll_id}/close", response_model=None)
async def poll_close(
    meeting_id: uuid.UUID,
    poll_id: uuid.UUID,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    meeting, _ = await perm.require_meeting_access(db, user, meeting_id, "edit_meeting")
    poll = await _poll_in(db, meeting, poll_id)
    poll.status = "closed"
    await db.commit()
    return JSONResponse({"poll": collab.poll_view(poll, user.id, True)})


# ---------------------------------------------------------------------------- attendance


class PingBody(BaseModel):
    leaving: bool = False


@router.post("/api/meetings/{meeting_id}/attendance/{identity}", response_model=None)
async def attendance_ping(
    meeting_id: uuid.UUID,
    identity: str,
    body: PingBody,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """The room says "still here" every minute and "leaving" when the page closes."""
    ratelimit.enforce(f"attendance:{user.id}", 120, 60)
    meeting, _ = await perm.require_meeting_access(db, user, meeting_id, "join_room")
    visit = await collab.find_visit(db, meeting.id, identity)
    if visit is None or visit.user_id != user.id:
        raise perm.not_found()
    collab.touch(visit, body.leaving)
    await db.commit()
    return JSONResponse({"ok": True})


async def attendance_rows(db: AsyncSession, meeting_id: uuid.UUID) -> list[collab.AttendanceRow]:
    visits = await db.execute(select(Attendance).where(Attendance.meeting_id == meeting_id))
    return collab.attendance_summary(list(visits.scalars().all()))


@router.get("/meetings/{meeting_id}/attendance.csv", response_model=None)
async def attendance_csv(
    meeting_id: uuid.UUID, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)
) -> Response:
    meeting, _ = await perm.require_meeting_access(db, user, meeting_id, "edit_meeting")
    rows = await attendance_rows(db, meeting.id)
    text = collab.attendance_csv(rows, lambda d: fmt_dt(d, user.timezone, False))
    return Response(
        "﻿" + text,  # the byte-order mark makes Excel read UTF-8 (Bangla names) correctly
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="attendance-{meeting.id}.csv"'},
    )


# --------------------------------------------------------------- lock and the waiting room


class SettingsBody(BaseModel):
    locked: bool | None = None
    waiting_room: bool | None = None


@router.post("/api/meetings/{meeting_id}/settings", response_model=None)
async def meeting_settings(
    request: Request,
    meeting_id: uuid.UUID,
    body: SettingsBody,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Host: lock the meeting (nobody new can join) and/or switch the guest waiting room."""
    meeting, _ = await perm.require_meeting_access(db, user, meeting_id, "moderate")
    if body.locked is not None:
        meeting.locked = body.locked
    if body.waiting_room is not None:
        meeting.waiting_room = body.waiting_room
    await audit.log(db, "meeting.settings", actor=user.id, target_type="meeting", target_id=meeting.id, request=request,
                    details={"locked": meeting.locked, "waiting_room": meeting.waiting_room})
    await db.commit()
    return JSONResponse({"locked": meeting.locked, "waiting_room": meeting.waiting_room})


@router.post("/meetings/{meeting_id}/settings", response_model=None)
async def meeting_settings_form(
    request: Request,
    meeting_id: uuid.UUID,
    waiting_room: Annotated[str, Form(max_length=5)] = "",
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """The same waiting-room switch as a plain form, for the meeting page."""
    meeting, _ = await perm.require_meeting_access(db, user, meeting_id, "moderate")
    meeting.waiting_room = waiting_room == "on"
    await audit.log(db, "meeting.settings", actor=user.id, target_type="meeting", target_id=meeting.id, request=request,
                    details={"waiting_room": meeting.waiting_room})
    await db.commit()
    return RedirectResponse(f"/meetings/{meeting.id}?ok=settings_saved", status_code=303)


@router.get("/api/meetings/{meeting_id}/waiting", response_model=None)
async def waiting_list(
    meeting_id: uuid.UUID, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)
) -> Response:
    ratelimit.enforce(f"waiting_read:{user.id}", 600, 60)
    meeting, _ = await perm.require_meeting_access(db, user, meeting_id, "moderate")
    rows = await db.execute(
        select(GuestAdmission)
        .where(GuestAdmission.meeting_id == meeting.id, GuestAdmission.status == "waiting")
        .order_by(GuestAdmission.created_at)
    )
    return JSONResponse(
        {
            "waiting": [{"id": str(a.id), "name": a.name} for a in rows.scalars().all()],
            "locked": meeting.locked,
            "waiting_room": meeting.waiting_room,
        }
    )


class DecisionBody(BaseModel):
    admit: bool


@router.post("/api/meetings/{meeting_id}/waiting/{admission_id}", response_model=None)
async def waiting_decide(
    request: Request,
    meeting_id: uuid.UUID,
    admission_id: uuid.UUID,
    body: DecisionBody,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    meeting, _ = await perm.require_meeting_access(db, user, meeting_id, "moderate")
    admission = await db.get(GuestAdmission, admission_id)
    if admission is None or admission.meeting_id != meeting.id:
        raise perm.not_found()
    admission.status = "admitted" if body.admit else "denied"
    admission.decided_at = utcnow()
    await audit.log(db, "guest.admit" if body.admit else "guest.deny", actor=user.id, target_type="meeting",
                    target_id=meeting.id, request=request, details={"admission_id": str(admission.id)})
    await db.commit()
    return JSONResponse({"status": admission.status})
