"""Forgot password: a one-time link by email (needs the server's email settings).

The answer to "send me a link" is always the same, so the page never tells anyone whether an
email address has an account. Links work once, for 30 minutes; only a hash of the token is kept.
Using a link signs the person out everywhere and clears a lockout. Two-step sign-in still applies.
"""
from __future__ import annotations

import secrets
from datetime import timedelta

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.clock import utcnow
from app.config import get_settings
from app.db import get_db
from app.models import PasswordReset, User
from app.security import ratelimit, sessions
from app.security.passwords import hash_password, validate_new_password
from app.services import audit, mailer
from app.templating import templates

router = APIRouter()

LINK_MINUTES = 30
SENT_TEXT = (
    "If that email address belongs to an active account, a link to choose a new password is on its "
    f"way. It works once, for {LINK_MINUTES} minutes. Check the spam folder too."
)


def _rate_limit(request: Request) -> None:
    ratelimit.enforce(f"password_reset:ip:{ratelimit.client_ip(request)}", 10, 900)


async def _valid_reset(db: AsyncSession, token: str) -> PasswordReset | None:
    if not token or len(token) > 200:
        return None
    row = (
        await db.execute(select(PasswordReset).where(PasswordReset.token_hash == sessions.hash_token(token)))
    ).scalar_one_or_none()
    if row is None or row.used_at is not None or utcnow() >= row.expires_at:
        return None
    return row


@router.get("/forgot-password", response_model=None)
async def forgot_form(request: Request) -> Response:
    return templates.TemplateResponse(
        request, "forgot_password.html", {"email_configured": get_settings().email_configured, "sent": False}
    )


@router.post("/forgot-password", response_model=None, dependencies=[Depends(_rate_limit)])
async def forgot_send(
    request: Request, email: str = Form("", max_length=254), db: AsyncSession = Depends(get_db)
) -> Response:
    address = email.strip().lower()
    if get_settings().email_configured and address:
        # A few requests per address per hour, so nobody can flood someone's inbox.
        allowed = ratelimit.hit(f"password_reset:email:{address}", 3, 3600)
        user = (await db.execute(select(User).where(User.email == address))).scalar_one_or_none()
        if allowed and user is not None and user.is_active:
            await _send_link(request, db, user)
        else:
            await audit.log(db, "password_reset.ignored", request=request,
                            details={"reason": "limited" if not allowed else "unknown_or_inactive"})
        await db.commit()
    return templates.TemplateResponse(
        request, "forgot_password.html", {"email_configured": get_settings().email_configured, "sent": True}
    )


async def _send_link(request: Request, db: AsyncSession, user: User) -> None:
    now = utcnow()
    # Only the newest link works.
    await db.execute(
        update(PasswordReset).where(PasswordReset.user_id == user.id, PasswordReset.used_at.is_(None))
        .values(used_at=now)
    )
    token = secrets.token_urlsafe(32)
    db.add(PasswordReset(user_id=user.id, token_hash=sessions.hash_token(token), created_at=now,
                         expires_at=now + timedelta(minutes=LINK_MINUTES), ip=ratelimit.client_ip(request)))
    mailer.queue(
        db, [user.id], "Reset your CSoft Meetings password",
        "Someone (hopefully you) asked to reset the password of your CSoft Meetings account.\n\n"
        f"The button below works once, for {LINK_MINUTES} minutes. If you did not ask for this, ignore this email: "
        "your password stays the same.",
        f"/reset-password?token={token}", required=True, button="Choose a new password",
    )
    await audit.log(db, "password_reset.requested", actor=user.id, target_type="user", target_id=user.id,
                    request=request)


@router.get("/reset-password", response_model=None)
async def reset_form(request: Request, token: str = "", db: AsyncSession = Depends(get_db)) -> Response:
    valid = await _valid_reset(db, token) is not None
    return templates.TemplateResponse(
        request, "reset_password.html", {"token": token if valid else "", "valid": valid, "error": None},
        status_code=200 if valid else 410,
    )


@router.post("/reset-password", response_model=None, dependencies=[Depends(_rate_limit)])
async def reset_save(
    request: Request,
    token: str = Form("", max_length=200),
    new_password: str = Form("", max_length=500),
    confirm_password: str = Form("", max_length=500),
    db: AsyncSession = Depends(get_db),
) -> Response:
    row = await _valid_reset(db, token)
    user = await db.get(User, row.user_id) if row is not None else None
    if row is None or user is None or not user.is_active:
        return templates.TemplateResponse(
            request, "reset_password.html", {"valid": False, "error": None}, status_code=410
        )
    error = validate_new_password(new_password)
    if error is None and new_password != confirm_password:
        error = "The two new passwords are not the same."
    if error is not None:
        return templates.TemplateResponse(
            request, "reset_password.html", {"token": token, "valid": True, "error": error}, status_code=422
        )
    row.used_at = utcnow()
    user.password_hash = hash_password(new_password)
    user.failed_logins = 0
    user.locked_until = None
    await sessions.destroy_user_sessions(db, user.id)
    await audit.log(db, "password_reset.done", actor=user.id, target_type="user", target_id=user.id, request=request)
    await db.commit()
    return RedirectResponse("/login?ok=reset", status_code=303)
