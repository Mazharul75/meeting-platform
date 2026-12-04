"""Guest join by link: name, consent notice and device check. Guests never get an account."""
from __future__ import annotations

from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.clock import utcnow
from app.config import get_settings
from app.db import get_db
from app.models import GuestAdmission, GuestInvite, Meeting
from app.security import ratelimit
from app.security.permissions import require_guest_access
from app.services import audit, collab, livekit_tokens, participant_names
from app.services import meetings as svc
from app.services.e2ee_keys import meeting_e2ee_key
from app.templating import templates

router = APIRouter()

_guest_limit = Depends(ratelimit.limit_by_ip("guest_join", 30, 60))
_guest_token_limit = Depends(ratelimit.limit_by_ip("guest_livekit_token", 30, 60))
_guest_knock_limit = Depends(ratelimit.limit_by_ip("guest_knock", 60, 60))
ADMISSION_HEADER = "x-admission-key"
MAX_WAITING = 100


async def _lookup(db: AsyncSession, token: str) -> tuple[GuestInvite, Meeting] | None:
    if not token or len(token) > 100:
        return None
    invite = (
        await db.execute(select(GuestInvite).where(GuestInvite.token_hash == svc.hash_guest_token(token)))
    ).scalar_one_or_none()
    if invite is None:
        return None
    meeting = (await db.execute(select(Meeting).where(Meeting.id == invite.meeting_id))).scalar_one()
    return invite, meeting


def _invalid(request: Request, reason: str = "invalid") -> Response:
    return templates.TemplateResponse(request, "guest_invalid.html", {"reason": reason}, status_code=404)


@router.get("/join/{token}", response_model=None, dependencies=[_guest_limit])
async def guest_join_page(request: Request, token: str, db: AsyncSession = Depends(get_db)) -> Response:
    found = await _lookup(db, token)
    if found is None:
        return _invalid(request)
    invite, meeting = found
    state = svc.guest_invite_state(invite, meeting)
    if state != "ok":
        return _invalid(request, state)
    require_guest_access(invite, meeting, "join_room")
    invite.use_count += 1
    await db.commit()
    return templates.TemplateResponse(request, "guest_join.html", {"meeting": meeting, "token": token, "step": "consent"})


@router.post("/join/{token}", response_model=None, dependencies=[_guest_limit])
async def guest_consent(
    request: Request,
    token: str,
    name: Annotated[str, Form(max_length=200)] = "",
    consent: Annotated[str, Form(max_length=10)] = "",
    db: AsyncSession = Depends(get_db),
) -> Response:
    found = await _lookup(db, token)
    if found is None:
        return _invalid(request)
    invite, meeting = found
    state = svc.guest_invite_state(invite, meeting)
    if state != "ok":
        return _invalid(request, state)
    require_guest_access(invite, meeting, "join_room")
    name = name.strip()[:60]
    errors: dict[str, str] = {}
    if not name:
        errors["name"] = "Please enter your name."
    if consent != "yes":
        errors["consent"] = "Please confirm that you understand this meeting may be recorded."
    if errors:
        return templates.TemplateResponse(
            request,
            "guest_join.html",
            {"meeting": meeting, "token": token, "step": "consent", "errors": errors, "name": name},
            status_code=422,
        )
    await audit.log(
        db, "guest.consent", target_type="meeting", target_id=meeting.id, request=request,
        details={"invite_id": str(invite.id)},
    )
    await db.commit()
    return templates.TemplateResponse(
        request, "guest_join.html", {"meeting": meeting, "token": token, "step": "lobby", "name": name}
    )


# ------------------------------------------------------------------------ online room (guest)


@router.get("/join/{token}/room", response_model=None, dependencies=[_guest_limit])
async def guest_room(request: Request, token: str, name: str = "", db: AsyncSession = Depends(get_db)) -> Response:
    found = await _lookup(db, token)
    if found is None:
        return _invalid(request)
    invite, meeting = found
    state = svc.guest_invite_state(invite, meeting)
    if state != "ok":
        return _invalid(request, state)
    require_guest_access(invite, meeting, "join_room")
    if not get_settings().livekit_configured:
        return templates.TemplateResponse(
            request, "errors/error.html",
            {"status": 503, "title": "Video is not set up yet",
             "message": "The administrator has not configured the online video service yet."},
            status_code=503,
        )
    display_name = collab.clean_guest_name(name)
    return templates.TemplateResponse(
        request,
        "room_online.html",
        {
            "meeting": meeting,
            "is_host": False,
            "is_staff": False,
            "can_edit": False,
            "can_record": False,
            "can_end": False,
            "room_config": {
                "meetingId": str(meeting.id),
                "tokenUrl": f"/join/{token}/livekit-token?name={quote(display_name)}",
                "participantsUrl": f"/join/{token}/participants",
                "endUrl": "",
                "muteUrlBase": "",
                "isHost": False,
                "isStaff": False,
                "canEdit": False,
                "apiBase": "",
                "attendanceUrlBase": f"/join/{token}/attendance",
                "knockUrl": f"/join/{token}/knock?name={quote(display_name)}",
                "locked": meeting.locked,
                "displayName": display_name,
            },
        },
    )


@router.post("/join/{token}/livekit-token", response_model=None, dependencies=[_guest_token_limit])
async def guest_livekit_token(
    request: Request, token: str, name: str = "", db: AsyncSession = Depends(get_db)
) -> Response:
    """Body is optional; the name may also arrive as a query string (see guest_room above),
    since a guest has no account or CSRF-protected session to attach a JSON body to safely."""
    found = await _lookup(db, token)
    if found is None:
        return _invalid(request)
    invite, meeting = found
    state = svc.guest_invite_state(invite, meeting)
    if state != "ok":
        return _invalid(request, state)
    require_guest_access(invite, meeting, "join_room")
    if not get_settings().livekit_configured:
        raise HTTPException(status_code=503, detail="Online video is not configured.")
    if meeting.status not in ("scheduled", "live"):
        raise HTTPException(status_code=409, detail="This meeting is closed.")
    if meeting.locked:
        return JSONResponse({"error": "locked", "message": "The host has locked this meeting."}, status_code=423)
    admission = await collab.admission_for_key(db, meeting.id, request.headers.get(ADMISSION_HEADER, ""))
    if admission is not None and admission.status == "denied":
        return JSONResponse({"error": "denied", "message": "The host did not let you in."}, status_code=403)
    if meeting.waiting_room and (admission is None or admission.status != "admitted"):
        return JSONResponse({"error": "waiting", "message": "Please wait for the host to let you in."}, status_code=403)
    settings = get_settings()
    if meeting.status == "scheduled":
        svc.transition(meeting, "live")
        await audit.log(db, "meeting.live", target_type="meeting", target_id=meeting.id, request=request)

    display_name = admission.name if admission is not None else collab.clean_guest_name(name)
    room_name = str(meeting.room_name)
    identity = livekit_tokens.new_identity()
    participant_names.register(room_name, identity, display_name)
    jwt_token = livekit_tokens.create_join_token(settings, room_name, identity)
    if admission is not None:
        admission.identity = identity
    collab.record_join(db, meeting.id, identity, guest_name=display_name)
    await audit.log(
        db, "livekit.token", target_type="meeting", target_id=meeting.id, request=request,
        details={"identity": identity, "guest": True},
    )
    await db.commit()
    return JSONResponse(
        {
            "url": settings.livekit_url,
            "token": jwt_token,
            "identity": identity,
            "display_name": display_name,
            "e2ee_key": meeting_e2ee_key(settings.master_key, meeting.id),
        }
    )


@router.get("/join/{token}/participants", response_model=None, dependencies=[_guest_limit])
async def guest_participants(request: Request, token: str, db: AsyncSession = Depends(get_db)) -> Response:
    found = await _lookup(db, token)
    if found is None:
        return _invalid(request)
    invite, meeting = found
    require_guest_access(invite, meeting, "join_room")
    return JSONResponse({"participants": participant_names.names_for_room(str(meeting.room_name))})


# ------------------------------------------------------------------- waiting room (guest)


@router.post("/join/{token}/knock", response_model=None, dependencies=[_guest_knock_limit])
async def guest_knock(request: Request, token: str, name: str = "", db: AsyncSession = Depends(get_db)) -> Response:
    """First call (no key): the guest asks to come in and gets a secret key for their browser.
    Later calls (with the key in the X-Admission-Key header): "has the host let me in yet?"."""
    found = await _lookup(db, token)
    if found is None:
        return _invalid(request)
    invite, meeting = found
    state = svc.guest_invite_state(invite, meeting)
    if state != "ok":
        return _invalid(request, state)
    require_guest_access(invite, meeting, "join_room")
    supplied = request.headers.get(ADMISSION_HEADER, "")
    if supplied:
        admission = await collab.admission_for_key(db, meeting.id, supplied)
        if admission is None:
            raise HTTPException(status_code=404, detail="Not found")
        status = admission.status
        if status == "waiting" and not meeting.waiting_room:  # the host switched the waiting room off
            admission.status = status = "admitted"
            admission.decided_at = utcnow()
            await db.commit()
        return JSONResponse({"status": status, "locked": meeting.locked})
    waiting = (
        await db.execute(
            select(func.count()).select_from(GuestAdmission)
            .where(GuestAdmission.meeting_id == meeting.id, GuestAdmission.status == "waiting")
        )
    ).scalar_one()
    if waiting >= MAX_WAITING:
        raise HTTPException(status_code=429, detail="Too many people are waiting. Please try again later.")
    key, key_hash = collab.new_admission_key()
    status = "waiting" if meeting.waiting_room else "admitted"
    db.add(GuestAdmission(meeting_id=meeting.id, invite_id=invite.id, name=collab.clean_guest_name(name),
                          key_hash=key_hash, status=status, decided_at=None if status == "waiting" else utcnow()))
    await db.commit()
    return JSONResponse({"key": key, "status": status, "locked": meeting.locked})


class GuestPing(BaseModel):
    leaving: bool = False


@router.post("/join/{token}/attendance/{identity}", response_model=None, dependencies=[_guest_knock_limit])
async def guest_attendance(
    request: Request, token: str, identity: str, body: GuestPing, db: AsyncSession = Depends(get_db)
) -> Response:
    found = await _lookup(db, token)
    if found is None:
        return _invalid(request)
    invite, meeting = found
    require_guest_access(invite, meeting, "join_room")
    visit = await collab.find_visit(db, meeting.id, identity)
    if visit is None or visit.user_id is not None:
        raise HTTPException(status_code=404, detail="Not found")
    collab.touch(visit, body.leaving)
    await db.commit()
    return JSONResponse({"ok": True})
