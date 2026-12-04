"""Dashboard, scheduling, meeting detail, invites, cancel, guest links, calendar file, lobby."""
from __future__ import annotations

import calendar as calendar_lib
import uuid
import zoneinfo
from datetime import UTC, date, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.clock import utcnow
from app.config import get_settings
from app.db import get_db
from app.deps import current_user
from app.models import GuestInvite, Meeting, MeetingMember, Poll, Recording, User
from app.routers import collab as collab_routes
from app.security import permissions as perm
from app.security import ratelimit
from app.services import audit, collab, livekit_tokens, mailer, notifications, participant_names, recurrence
from app.services import meetings as svc
from app.services.ics import meeting_ics, meetings_ics
from app.templating import templates

router = APIRouter()


async def _end_meeting(db: AsyncSession, meeting: Meeting, user: User, request: Request) -> None:
    """Shared by both end-meeting routes: moves the meeting to 'ended' and closes the LiveKit
    room so nobody can stay connected (plan Flow B step 6)."""
    svc.transition(meeting, "ended")
    await audit.log(db, "meeting.end", actor=user.id, target_type="meeting", target_id=meeting.id, request=request)
    await livekit_tokens.close_room(get_settings(), str(meeting.room_name))
    participant_names.forget_room(str(meeting.room_name))


def _tz_names() -> list[str]:
    return sorted(zoneinfo.available_timezones())


async def _staff_choices(db: AsyncSession, exclude: uuid.UUID) -> list[User]:
    stmt = select(User).where(User.is_active.is_(True), User.id != exclude).order_by(User.display_name)
    return list((await db.execute(stmt)).scalars().all())


# ------------------------------------------------------------------------------ dashboard


@router.get("/", response_model=None)
async def dashboard(
    request: Request, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)
) -> Response:
    now = utcnow()
    visible = perm.visible_meeting_filter(user)
    upcoming = (
        (
            await db.execute(
                select(Meeting)
                .where(
                    visible,
                    Meeting.status.in_(["scheduled", "live"]),
                    Meeting.scheduled_end >= now - timedelta(hours=1),
                )
                .order_by(Meeting.scheduled_start)
                .limit(20)
            )
        )
        .scalars()
        .all()
    )
    recent = (
        (
            await db.execute(
                select(Recording)
                .join(Meeting, Recording.meeting_id == Meeting.id)
                .where(visible, Recording.status != "deleted")
                .order_by(Recording.created_at.desc())
                .limit(5)
            )
        )
        .scalars()
        .all()
    )
    used = await svc.storage_used_bytes(db)
    quota = get_settings().storage_quota_bytes
    percent = min(100, int(used * 100 / quota)) if quota else 0
    expired_count, expired_bytes = (0, 0)
    if user.role == "admin":
        expired_count, expired_bytes = await svc.expired_recordings_summary(db)
    cleaned = request.query_params.get("cleaned", "")
    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "upcoming": upcoming,
            "recent": recent,
            "used": used,
            "quota": quota,
            "percent": percent,
            "expired_count": expired_count,
            "expired_bytes": expired_bytes,
            "retention_days": get_settings().recording_retention_days,
            "cleaned": int(cleaned) if cleaned.isdigit() else None,
        },
    )


@router.get("/meetings", response_model=None)
async def meetings_library(
    request: Request, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)
) -> Response:
    """Every meeting this user may see - host or invited staff, or every meeting for an admin
    (same visibility rule as the dashboard and the recordings library) - searchable client-side,
    unlike the dashboard's "next 20 upcoming" snippet."""
    rows = (
        (
            await db.execute(
                select(Meeting)
                .where(perm.visible_meeting_filter(user))
                .order_by(Meeting.scheduled_start.desc())
                .limit(300)
            )
        )
        .scalars()
        .all()
    )
    template = "_meetings_table.html" if request.headers.get("hx-request") else "meetings_library.html"
    return templates.TemplateResponse(request, template, {"meetings": rows})


# ------------------------------------------------------------------------------ scheduling


async def _new_form(
    request: Request,
    user: User,
    db: AsyncSession,
    values: dict[str, object],
    errors: dict[str, str],
    status: int = 200,
) -> Response:
    return templates.TemplateResponse(
        request,
        "meeting_new.html",
        {
            "repeats": recurrence.REPEATS,
            "staff": await _staff_choices(db, user.id),
            "timezones": _tz_names(),
            "values": values,
            "errors": errors,
        },
        status_code=status,
    )


@router.get("/meetings/new", response_model=None)
async def meeting_new(
    request: Request, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)
) -> Response:
    values = {"timezone": user.timezone, "duration": 60, "mode": "online", "invited": []}
    return await _new_form(request, user, db, values, {})


@router.post("/meetings/new", response_model=None)
async def meeting_create(
    request: Request,
    title: Annotated[str, Form(max_length=1000)] = "",
    description: Annotated[str, Form(max_length=10000)] = "",
    mode: Annotated[str, Form(max_length=20)] = "online",
    start: Annotated[str, Form(max_length=40)] = "",
    duration: Annotated[int, Form()] = 60,
    timezone: Annotated[str, Form(max_length=100)] = "",
    user_ids: Annotated[list[uuid.UUID], Form()] = [],  # noqa: B006
    repeat: Annotated[str, Form(max_length=20)] = "none",
    repeat_count: Annotated[int, Form()] = 4,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    ratelimit.enforce(f"meeting_create:{user.id}", 30, 3600)
    parsed, errors = svc.parse_meeting_form(title, description, mode, start, duration, timezone.strip())
    if repeat not in recurrence.REPEATS:
        errors["repeat"] = "Please choose how the meeting repeats."
    elif repeat != "none" and not (recurrence.MIN_COUNT <= repeat_count <= recurrence.MAX_COUNT):
        errors["repeat"] = f"A series has {recurrence.MIN_COUNT} to {recurrence.MAX_COUNT} meetings."
    invitees: list[User] = []
    if user_ids:
        invitees = list(
            (
                await db.execute(
                    select(User).where(User.id.in_(user_ids), User.is_active.is_(True), User.id != user.id)
                )
            )
            .scalars()
            .all()
        )
        if len(invitees) != len(set(user_ids) - {user.id}):
            errors["invited"] = "One of the invited people is not valid."
    if parsed is None or errors:
        values = {
            "title": title,
            "description": description,
            "mode": mode,
            "start": start,
            "duration": duration,
            "timezone": timezone,
            "invited": [str(i) for i in user_ids],
            "repeat": repeat,
            "repeat_count": repeat_count,
        }
        return await _new_form(request, user, db, values, errors, status=422)

    dates = recurrence.occurrences(parsed.start_utc, parsed.end_utc, parsed.timezone, repeat, repeat_count)
    series_id = uuid.uuid4() if len(dates) > 1 else None
    first: Meeting | None = None
    created: list[Meeting] = []
    for start_at, end_at in dates:
        meeting = Meeting(
            id=uuid.uuid4(),
            title=parsed.title,
            description=parsed.description,
            mode=parsed.mode,
            scheduled_start=start_at,
            scheduled_end=end_at,
            timezone=parsed.timezone,
            host_id=user.id,
            status="scheduled",
            room_name=uuid.uuid4(),
            series_id=series_id,
        )
        meeting.members.append(MeetingMember(user_id=user.id, role="host"))
        for person in invitees:
            meeting.members.append(MeetingMember(user_id=person.id, role="member"))
        db.add(meeting)
        created.append(meeting)
        first = first or meeting
    if first is None:  # occurrences() always returns the first meeting; this is only a safety net
        raise HTTPException(status_code=422, detail="No meeting dates.")
    await db.flush()
    when = svc.to_local(first.scheduled_start, user.timezone).strftime("%a %d %b, %H:%M")
    series_note = f" ({len(dates)} meetings, {recurrence.REPEATS[repeat].lower()})" if series_id else ""
    notifications.notify(
        db, (p.id for p in invitees), "invited",
        f"{user.display_name} invited you to \"{first.title}\" on {when}{series_note}.", f"/meetings/{first.id}",
        calendar=_calendar(created),
    )
    await audit.log(
        db, "meeting.create", actor=user.id, target_type="meeting", target_id=first.id, request=request,
        details={"mode": first.mode, "invited": len(invitees), "repeat": repeat, "meetings": len(dates)},
    )
    await db.commit()
    return RedirectResponse(f"/meetings/{first.id}?ok=meeting_created", status_code=303)


@router.post("/meetings/instant", response_model=None)
async def meeting_instant(
    request: Request, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)
) -> Response:
    """"Meet now": an online meeting starting this minute, straight to the device check."""
    ratelimit.enforce(f"meeting_create:{user.id}", 30, 3600)
    now = utcnow()
    meeting = Meeting(
        id=uuid.uuid4(),
        title=f"Instant meeting - {user.display_name}"[:200],
        description="",
        mode="online",
        scheduled_start=now,
        scheduled_end=now + timedelta(minutes=60),
        timezone=user.timezone,
        host_id=user.id,
        status="scheduled",
        room_name=uuid.uuid4(),
    )
    meeting.members.append(MeetingMember(user_id=user.id, role="host"))
    db.add(meeting)
    await db.flush()
    await audit.log(db, "meeting.create", actor=user.id, target_type="meeting", target_id=meeting.id, request=request,
                    details={"instant": True})
    await db.commit()
    return RedirectResponse(f"/meetings/{meeting.id}/lobby", status_code=303)


# -------------------------------------------------------------------------------- calendar


def _month_or_current(month: str, tz_name: str) -> date:
    try:
        parsed = datetime.strptime(month, "%Y-%m")
        if 2000 <= parsed.year <= 2100:
            return parsed.date().replace(day=1)
    except ValueError:
        pass
    return svc.to_local(utcnow(), tz_name).date().replace(day=1)


@router.get("/calendar", response_model=None)
async def calendar_page(
    request: Request, month: str = "", user: User = Depends(current_user), db: AsyncSession = Depends(get_db)
) -> Response:
    """Month view of every meeting this person may see, in their own time zone (weeks start on
    Sunday, the first working day in Bangladesh)."""
    first = _month_or_current(month, user.timezone)
    zone = zoneinfo.ZoneInfo(user.timezone)
    days_in_month = calendar_lib.monthrange(first.year, first.month)[1]
    grid_start = first - timedelta(days=(first.weekday() + 1) % 7)  # back to Sunday
    weeks_needed = -(-((first - grid_start).days + days_in_month) // 7)
    grid_end = grid_start + timedelta(days=7 * weeks_needed)
    window_start = datetime.combine(grid_start, datetime.min.time(), tzinfo=zone).astimezone(UTC)
    window_end = datetime.combine(grid_end, datetime.min.time(), tzinfo=zone).astimezone(UTC)
    rows = await db.execute(
        select(Meeting)
        .where(
            perm.visible_meeting_filter(user),
            Meeting.status != "cancelled",
            Meeting.scheduled_start >= window_start,
            Meeting.scheduled_start < window_end,
        )
        .order_by(Meeting.scheduled_start)
    )
    by_day: dict[date, list[Meeting]] = {}
    for m in rows.scalars().all():
        by_day.setdefault(svc.to_local(m.scheduled_start, user.timezone).date(), []).append(m)
    weeks = [[grid_start + timedelta(days=w * 7 + d) for d in range(7)] for w in range(weeks_needed)]
    prev_month = (first - timedelta(days=1)).replace(day=1)
    next_month = (first + timedelta(days=days_in_month)).replace(day=1)
    return templates.TemplateResponse(
        request,
        "calendar.html",
        {
            "first": first,
            "weeks": weeks,
            "by_day": by_day,
            "today": svc.to_local(utcnow(), user.timezone).date(),
            "prev_month": prev_month.strftime("%Y-%m"),
            "next_month": next_month.strftime("%Y-%m"),
            "day_names": ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"],
        },
    )


# ---------------------------------------------------------------------------------- detail


async def _detail_page(
    request: Request,
    db: AsyncSession,
    user: User,
    meeting: Meeting,
    role: perm.Role,
    new_link: str | None = None,
    status: int = 200,
    error: str | None = None,
) -> Response:
    can = {a: perm.is_allowed(role, a) for a in perm.ALL_ACTIONS}
    invites: list[GuestInvite] = []
    if can["manage_guest_links"]:
        invites = list(
            (await db.execute(select(GuestInvite).where(GuestInvite.meeting_id == meeting.id).order_by(GuestInvite.valid_from)))
            .scalars()
            .all()
        )
    recordings = list(
        (
            await db.execute(
                select(Recording)
                .where(Recording.meeting_id == meeting.id, Recording.status != "deleted")
                .order_by(Recording.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    invited_ids = {m.user_id for m in meeting.members}
    staff = await _staff_choices(db, meeting.host_id)
    series: list[Meeting] = []
    if meeting.series_id is not None:
        series = list(
            (await db.execute(select(Meeting).where(Meeting.series_id == meeting.series_id).order_by(Meeting.scheduled_start)))
            .scalars()
            .all()
        )
    agenda = await collab_routes.agenda_items(db, meeting.id)
    attendance = await collab_routes.attendance_rows(db, meeting.id) if can["edit_meeting"] else []
    polls = (await db.execute(select(Poll).where(Poll.meeting_id == meeting.id).order_by(Poll.created_at))).scalars().all()
    return templates.TemplateResponse(
        request,
        "meeting_detail.html",
        {
            "agenda": agenda,
            "agenda_minutes": sum(i.minutes for i in agenda),
            "attendance": attendance,
            "polls": [collab.poll_view(p, user.id, can["edit_meeting"]) for p in polls],
            "notes_config": {"url": f"/api/meetings/{meeting.id}/notes"},
            "meeting": meeting,
            "role": role,
            "can": can,
            "invites": invites,
            "recordings": recordings,
            "new_link": new_link,
            "error": error,
            "now": utcnow(),
            "uninvited_staff": [s for s in staff if s.id not in invited_ids],
            "series": series,
            "invite_state": svc.guest_invite_state,
        },
        status_code=status,
    )


@router.get("/meetings/{meeting_id}", response_model=None)
async def meeting_detail(
    request: Request,
    meeting_id: uuid.UUID,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    meeting, role = await perm.require_meeting_access(db, user, meeting_id, "view_meeting")
    return await _detail_page(request, db, user, meeting, role)


@router.get("/meetings/{meeting_id}/calendar.ics", response_model=None)
async def calendar_file(
    request: Request,
    meeting_id: uuid.UUID,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    meeting, _ = await perm.require_meeting_access(db, user, meeting_id, "view_meeting")
    body = meeting_ics(meeting, get_settings().app_base_url)
    return Response(
        body,
        media_type="text/calendar; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="meeting.ics"'},
    )


@router.post("/meetings/{meeting_id}/cancel", response_model=None)
async def meeting_cancel(
    request: Request,
    meeting_id: uuid.UUID,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    meeting, role = await perm.require_meeting_access(db, user, meeting_id, "edit_meeting")
    try:
        svc.transition(meeting, "cancelled")
    except svc.IllegalTransition:
        return await _detail_page(
            request, db, user, meeting, role, status=409, error="Only a meeting that has not started can be cancelled."
        )
    await audit.log(db, "meeting.cancel", actor=user.id, target_type="meeting", target_id=meeting.id, request=request)
    _notify_cancelled(db, user, [meeting])
    await db.commit()
    return RedirectResponse(f"/meetings/{meeting.id}?ok=cancelled", status_code=303)


def _calendar(meetings: list[Meeting]) -> str | None:
    """The .ics file attached to invitation and cancellation emails (none when email is off)."""
    if not mailer.enabled() or not meetings:
        return None
    return meetings_ics(meetings, get_settings().app_base_url).decode()


def _notify_cancelled(db: AsyncSession, actor: User, meetings: list[Meeting]) -> None:
    if not meetings:
        return
    first = meetings[0]
    when = svc.to_local(first.scheduled_start, first.timezone).strftime("%a %d %b, %H:%M")
    more = f" and {len(meetings) - 1} later meeting(s) in the series" if len(meetings) > 1 else ""
    notifications.notify(
        db, (m.user_id for m in first.members if m.user_id != actor.id), "cancelled",
        f"{actor.display_name} cancelled \"{first.title}\" on {when}{more}.", f"/meetings/{first.id}",
        calendar=_calendar(meetings),
    )


@router.post("/meetings/{meeting_id}/cancel-series", response_model=None)
async def meeting_cancel_series(
    request: Request,
    meeting_id: uuid.UUID,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Cancels this meeting and every later one in its series that has not started yet."""
    meeting, role = await perm.require_meeting_access(db, user, meeting_id, "edit_meeting")
    if meeting.series_id is None:
        return await _detail_page(request, db, user, meeting, role, status=409, error="This meeting is not part of a series.")
    later = (
        await db.execute(
            select(Meeting)
            .where(
                Meeting.series_id == meeting.series_id,
                Meeting.scheduled_start >= meeting.scheduled_start,
                Meeting.status == "scheduled",
            )
            .order_by(Meeting.scheduled_start)
        )
    ).scalars().all()
    for m in later:
        svc.transition(m, "cancelled")
    await audit.log(db, "meeting.cancel_series", actor=user.id, target_type="meeting", target_id=meeting.id,
                    request=request, details={"cancelled": len(later)})
    _notify_cancelled(db, user, list(later))
    await db.commit()
    return RedirectResponse(f"/meetings/{meeting.id}?ok=series_cancelled", status_code=303)


@router.post("/meetings/{meeting_id}/invite", response_model=None)
async def meeting_invite(
    request: Request,
    meeting_id: uuid.UUID,
    user_ids: Annotated[list[uuid.UUID], Form()] = [],  # noqa: B006
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    ratelimit.enforce(f"meeting_invite:{user.id}", 60, 3600)
    meeting, role = await perm.require_meeting_access(db, user, meeting_id, "edit_meeting")
    if meeting.status not in ("scheduled", "live"):
        return await _detail_page(request, db, user, meeting, role, status=409, error="This meeting is closed.")
    existing = {m.user_id for m in meeting.members}
    people = (
        (await db.execute(select(User).where(User.id.in_(user_ids), User.is_active.is_(True))))
        .scalars()
        .all()
    )
    added: list[uuid.UUID] = []
    for person in people:
        if person.id not in existing:
            meeting.members.append(MeetingMember(user_id=person.id, role="member"))
            added.append(person.id)
    when = svc.to_local(meeting.scheduled_start, meeting.timezone).strftime("%a %d %b, %H:%M")
    notifications.notify(
        db, added, "invited", f"{user.display_name} invited you to \"{meeting.title}\" on {when}.", f"/meetings/{meeting.id}",
        calendar=_calendar([meeting]),
    )
    await audit.log(
        db, "meeting.invite", actor=user.id, target_type="meeting", target_id=meeting.id, request=request,
        details={"added": len(added)},
    )
    await db.commit()
    return RedirectResponse(f"/meetings/{meeting.id}?ok=invited", status_code=303)


# ---------------------------------------------------------------------------- guest links


@router.post("/meetings/{meeting_id}/guest-links", response_model=None)
async def guest_link_create(
    request: Request,
    meeting_id: uuid.UUID,
    label: Annotated[str, Form(max_length=100)] = "",
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    meeting, role = await perm.require_meeting_access(db, user, meeting_id, "manage_guest_links")
    if meeting.mode != "online" or meeting.status not in ("scheduled", "live"):
        return await _detail_page(
            request, db, user, meeting, role, status=409, error="Guest links only work for open online meetings."
        )
    token, invite = svc.new_guest_invite(meeting, label)
    db.add(invite)
    await db.flush()
    await audit.log(
        db, "guest_link.create", actor=user.id, target_type="meeting", target_id=meeting.id, request=request,
        details={"invite_id": str(invite.id)},
    )
    await db.commit()
    link = f"{get_settings().app_base_url.rstrip('/')}/join/{token}"
    # Rendered directly (not redirected) so the link is shown exactly once.
    return await _detail_page(request, db, user, meeting, role, new_link=link)


@router.delete("/meetings/{meeting_id}/guest-links/{invite_id}", response_model=None)
async def guest_link_revoke(
    request: Request,
    meeting_id: uuid.UUID,
    invite_id: uuid.UUID,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    meeting, _ = await perm.require_meeting_access(db, user, meeting_id, "manage_guest_links")
    invite = (
        await db.execute(
            select(GuestInvite).where(GuestInvite.id == invite_id, GuestInvite.meeting_id == meeting.id)
        )
    ).scalar_one_or_none()
    if invite is None:
        raise perm.not_found()
    if invite.revoked_at is None:
        invite.revoked_at = utcnow()
    await audit.log(
        db, "guest_link.revoke", actor=user.id, target_type="meeting", target_id=meeting.id, request=request,
        details={"invite_id": str(invite.id)},
    )
    await db.commit()
    return Response(status_code=204, headers={"HX-Refresh": "true"})


# ------------------------------------------------------------------------- lobby and end


@router.get("/meetings/{meeting_id}/lobby", response_model=None)
async def meeting_lobby(
    request: Request,
    meeting_id: uuid.UUID,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    meeting, role = await perm.require_meeting_access(db, user, meeting_id, "join_room")
    if meeting.status not in ("scheduled", "live"):
        # An old link (calendar invite, chat) to a meeting that is over: show the meeting page,
        # which says it has ended and lists its recordings, rather than "page not found".
        return RedirectResponse(f"/meetings/{meeting.id}", status_code=303)
    return templates.TemplateResponse(
        request,
        "lobby.html",
        {"meeting": meeting, "role": role, "guest": False, "display_name": user.display_name},
    )


@router.post("/api/meetings/{meeting_id}/end", response_model=None)
async def meeting_end(
    request: Request,
    meeting_id: uuid.UUID,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    meeting, _ = await perm.require_meeting_access(db, user, meeting_id, "record")
    try:
        await _end_meeting(db, meeting, user, request)
    except svc.IllegalTransition:
        raise HTTPException(status_code=409, detail="Only a live meeting can be ended.") from None
    await db.commit()
    return JSONResponse({"status": "ended"})


@router.post("/meetings/{meeting_id}/end", response_model=None)
async def meeting_end_form(
    request: Request,
    meeting_id: uuid.UUID,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    meeting, role = await perm.require_meeting_access(db, user, meeting_id, "record")
    try:
        await _end_meeting(db, meeting, user, request)
    except svc.IllegalTransition:
        return await _detail_page(
            request, db, user, meeting, role, status=409, error="Only a live meeting can be ended."
        )
    await db.commit()
    return RedirectResponse(f"/meetings/{meeting.id}", status_code=303)


@router.get("/meetings/{meeting_id}/room", response_model=None)
async def meeting_room(
    request: Request,
    meeting_id: uuid.UUID,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    meeting, role = await perm.require_meeting_access(db, user, meeting_id, "join_room")
    if meeting.status not in ("scheduled", "live") or meeting.mode != "online":
        return RedirectResponse(f"/meetings/{meeting.id}", status_code=303)
    if not get_settings().livekit_configured:
        return templates.TemplateResponse(
            request, "errors/error.html",
            {"status": 503, "title": "Video is not set up yet",
             "message": "The administrator has not configured the online video service yet."},
            status_code=503,
        )
    return templates.TemplateResponse(
        request,
        "room_online.html",
        {
            "meeting": meeting,
            "is_host": perm.is_allowed(role, "moderate"),
            "is_staff": True,
            "can_edit": perm.is_allowed(role, "edit_meeting"),
            "can_record": perm.is_allowed(role, "record"),
            "can_end": perm.is_allowed(role, "record"),
            "room_config": {
                "meetingId": str(meeting.id),
                "tokenUrl": f"/api/meetings/{meeting.id}/livekit-token",
                "participantsUrl": f"/api/meetings/{meeting.id}/participants",
                "endUrl": f"/api/meetings/{meeting.id}/end",
                "muteUrlBase": f"/api/meetings/{meeting.id}/participants",
                "isHost": perm.is_allowed(role, "moderate"),
                "isStaff": True,
                "canEdit": perm.is_allowed(role, "edit_meeting"),
                "apiBase": f"/api/meetings/{meeting.id}",
                "attendanceUrlBase": f"/api/meetings/{meeting.id}/attendance",
                "knockUrl": "",
                "locked": meeting.locked,
                "displayName": user.display_name,
            },
        },
    )
