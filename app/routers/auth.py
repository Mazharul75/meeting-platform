"""Login and logout with lockout, rate limiting and a generic error message, plus the second
step (a code from an authenticator app) for people who turned two-step sign-in on."""
from __future__ import annotations

import hashlib
import hmac
import time
import uuid
from datetime import timedelta

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.clock import utcnow
from app.config import get_settings
from app.db import get_db
from app.deps import resolve_session
from app.models import User
from app.security import ratelimit, sessions, totp
from app.security.passwords import verify_password
from app.services import audit
from app.templating import templates

router = APIRouter()


def _login_rate_limit(request: Request) -> None:
    ratelimit.enforce(f"login:ip:{ratelimit.client_ip(request)}", get_settings().login_rate_per_minute, 60)

TWO_STEP_SECONDS = 300  # time to type the code after the password was right
TWO_STEP_ERROR = "That code is not right. Use the 6-digit code your authenticator app shows now, or a recovery code."
NOTICES = {
    "reset": "Your password was changed. Please sign in with the new password.",
    "expired": "The sign-in took too long. Please enter your email and password again.",
}

LOGIN_ERROR = (
    "Invalid email or password. After 5 wrong attempts in a row, "
    "the account is locked for 15 minutes."
)


@router.get("/login", response_model=None)
async def login_form(request: Request, db: AsyncSession = Depends(get_db)) -> Response:
    if await resolve_session(request, db):
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(
        request, "login.html", _login_context(notice=NOTICES.get(request.query_params.get("ok", "")))
    )


def _login_context(error: str | None = None, notice: str | None = None) -> dict[str, object]:
    return {"error": error, "notice": notice, "email_configured": get_settings().email_configured}


def two_step_cookie_name() -> str:
    return "__Host-two-step" if get_settings().cookie_secure else "two_step"


def _two_step_sig(user: User, expires: int) -> str:
    # The password hash is part of the signature: changing the password cancels a half-done sign-in.
    key = get_settings().secret_key.encode() or b"dev-only-insecure-key"
    material = f"two-step:{user.id}:{expires}:{user.password_hash}".encode()
    return hmac.new(key, material, hashlib.sha256).hexdigest()


def two_step_token(user: User, now: float | None = None) -> str:
    expires = int((time.time() if now is None else now) + TWO_STEP_SECONDS)
    return f"{user.id}.{expires}.{_two_step_sig(user, expires)}"


async def _two_step_user(request: Request, db: AsyncSession) -> User | None:
    """The person half-way through signing in (password right, code not yet given), or None."""
    try:
        raw_id, raw_expires, sig = (request.cookies.get(two_step_cookie_name()) or "").split(".")
        user_id, expires = uuid.UUID(raw_id), int(raw_expires)
    except ValueError:
        return None
    if expires < time.time():
        return None
    user = await db.get(User, user_id)
    if user is None or not user.is_active or user.totp_enabled_at is None:
        return None
    return user if hmac.compare_digest(_two_step_sig(user, expires), sig) else None


async def _finish_login(request: Request, db: AsyncSession, user: User, method: str) -> Response:
    settings = get_settings()
    user.failed_logins = 0
    user.locked_until = None
    user.last_login_at = utcnow()
    token, _ = await sessions.create_session(db, user, request)
    await audit.log(db, "login.ok", actor=user.id, target_type="user", target_id=user.id, request=request,
                    details={"method": method})
    await db.commit()
    response = RedirectResponse("/", status_code=303)
    sessions.set_cookie(response, sessions.cookie_name(), token, max_age=settings.session_absolute_days * 86400)
    sessions.clear_cookie(response, two_step_cookie_name())
    return response


async def _count_failure(request: Request, db: AsyncSession, user: User, action: str) -> None:
    settings = get_settings()
    user.failed_logins += 1
    if user.failed_logins >= settings.login_max_failures:
        user.locked_until = utcnow() + timedelta(minutes=settings.login_lock_minutes)
        user.failed_logins = 0
        await audit.log(db, "login.locked", actor=user.id, target_type="user", target_id=user.id, request=request)
    await audit.log(db, action, actor=user.id, target_type="user", target_id=user.id, request=request)


@router.post(
    "/login",
    response_model=None,
    dependencies=[Depends(_login_rate_limit)],
)
async def login(
    request: Request,
    email: str = Form("", max_length=254),
    password: str = Form("", max_length=500),
    db: AsyncSession = Depends(get_db),
) -> Response:
    now = utcnow()
    user = (
        await db.execute(select(User).where(User.email == email.strip().lower()))
    ).scalar_one_or_none()
    if user is not None and not user.is_active:
        user = None
    locked = user is not None and user.locked_until is not None and now < user.locked_until
    # Always verify (against a dummy hash for unknown users) so timing does not reveal accounts.
    password_ok = verify_password(user.password_hash if user else None, password)

    if user is not None and password_ok and not locked:
        if user.totp_enabled_at is None:
            return await _finish_login(request, db, user, "password")
        # Password right; the authenticator code is asked for on the next page.
        await audit.log(db, "login.password_ok", actor=user.id, target_type="user", target_id=user.id,
                        request=request)
        await db.commit()
        response = RedirectResponse("/login/verify", status_code=303)
        sessions.set_cookie(response, two_step_cookie_name(), two_step_token(user), max_age=TWO_STEP_SECONDS)
        return response

    if user is not None and locked:
        await audit.log(db, "login.blocked", actor=user.id, target_type="user", target_id=user.id, request=request)
    elif user is not None:
        await _count_failure(request, db, user, "login.failed")
    else:
        await audit.log(db, "login.failed", request=request, details={"reason": "unknown_or_inactive"})
    await db.commit()
    return templates.TemplateResponse(request, "login.html", _login_context(LOGIN_ERROR), status_code=401)


@router.get("/login/verify", response_model=None)
async def two_step_form(request: Request, db: AsyncSession = Depends(get_db)) -> Response:
    if await _two_step_user(request, db) is None:
        return RedirectResponse("/login?ok=expired", status_code=303)
    return templates.TemplateResponse(request, "login_verify.html", {"error": None})


@router.post("/login/verify", response_model=None, dependencies=[Depends(_login_rate_limit)])
async def two_step_verify(
    request: Request, code: str = Form("", max_length=40), db: AsyncSession = Depends(get_db)
) -> Response:
    user = await _two_step_user(request, db)
    if user is None:
        return RedirectResponse("/login?ok=expired", status_code=303)
    now = utcnow()
    if user.locked_until is not None and now < user.locked_until:
        await audit.log(db, "login.blocked", actor=user.id, target_type="user", target_id=user.id, request=request)
        await db.commit()
        response = RedirectResponse("/login", status_code=303)
        sessions.clear_cookie(response, two_step_cookie_name())
        return response
    secret = totp.unseal(user.id, user.totp_secret)
    step = totp.verify(secret, code, user.totp_last_step) if secret else None
    if step is not None:
        user.totp_last_step = step
        return await _finish_login(request, db, user, "authenticator")
    remaining = totp.use_recovery_code(user.recovery_codes, code) if len(totp.clean_code(code)) > 6 else None
    if remaining is not None:
        user.recovery_codes = remaining
        return await _finish_login(request, db, user, "recovery_code")
    await _count_failure(request, db, user, "login.code_failed")
    await db.commit()
    return templates.TemplateResponse(request, "login_verify.html", {"error": TWO_STEP_ERROR}, status_code=401)


@router.post("/logout", response_model=None)
async def logout(request: Request, db: AsyncSession = Depends(get_db)) -> Response:
    token = request.cookies.get(sessions.cookie_name())
    session = await resolve_session(request, db)
    if session is not None:
        await audit.log(db, "logout", actor=session.user_id, request=request)
    await sessions.destroy_session(db, token)
    await db.commit()
    response = RedirectResponse("/login", status_code=303)
    sessions.clear_cookie(response, sessions.cookie_name())
    sessions.clear_cookie(response, two_step_cookie_name())
    return response
