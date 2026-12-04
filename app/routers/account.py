"""Each person's own account page: name, time zone, email notifications, password, two-step
sign-in and devices."""
from __future__ import annotations

from functools import lru_cache
from typing import Any
from zoneinfo import available_timezones

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.clock import utcnow
from app.config import get_settings
from app.db import get_db
from app.deps import current_user, resolve_session
from app.models import Session, User
from app.security import ratelimit, totp
from app.security.passwords import hash_password, validate_new_password, verify_password
from app.services import audit
from app.services.meetings import valid_timezone
from app.templating import templates

router = APIRouter()

NOTICES = {
    "profile": "Your details were saved.",
    "changed": "Your password was changed. Every other device was signed out.",
    "devices": "Every other device was signed out.",
    "two_step_off": "Two-step sign-in is off. Signing in now needs only your password.",
    "two_step_cancelled": "Setting up two-step sign-in was cancelled.",
}


@lru_cache(maxsize=1)
def timezone_names() -> list[str]:
    return sorted(n for n in available_timezones() if "/" in n and not n.startswith(("Etc/", "SystemV/")))


def device_name(user_agent: str | None) -> str:
    """A short, readable name for a browser user-agent string ("Edge on Windows")."""
    ua = user_agent or ""
    browser = next(
        (name for key, name in (("Edg/", "Edge"), ("OPR/", "Opera"), ("Firefox/", "Firefox"),
                                ("Chrome/", "Chrome"), ("Safari/", "Safari")) if key in ua),
        "Browser",
    )
    system = next(
        (name for key, name in (("Windows", "Windows"), ("Android", "Android"), ("iPhone", "iPhone"),
                                ("iPad", "iPad"), ("Mac OS", "macOS"), ("Linux", "Linux")) if key in ua),
        "",
    )
    return f"{browser} on {system}" if system else browser


def two_step_context(user: User) -> dict[str, Any]:
    info: dict[str, Any] = {"enabled": user.totp_enabled_at is not None, "enabled_at": user.totp_enabled_at,
                            "codes_left": len(user.recovery_codes or []), "pending": False}
    if user.totp_enabled_at is None and user.totp_secret:
        secret = totp.unseal(user.id, user.totp_secret)
        if secret:
            uri = totp.otpauth_uri(secret, user.email)
            info.update(pending=True, key=totp.grouped(secret), qr=totp.qr_svg(uri))
    return info


async def _page(
    request: Request, db: AsyncSession, user: User, *, errors: dict[str, str] | None = None,
    values: dict[str, Any] | None = None, status: int = 200, new_codes: list[str] | None = None,
) -> Response:
    current = await resolve_session(request, db)
    rows = (
        await db.execute(select(Session).where(Session.user_id == user.id).order_by(Session.last_seen_at.desc()))
    ).scalars().all()
    devices = [
        {"name": device_name(s.user_agent), "ip": s.ip or "", "last_seen": s.last_seen_at, "created": s.created_at,
         "current": current is not None and s.id == current.id}
        for s in rows
    ]
    return templates.TemplateResponse(
        request,
        "account.html",
        {
            "nav": "account",
            "errors": errors or {},
            "values": values or {"display_name": user.display_name, "timezone": user.timezone,
                                 "email_notifications": user.email_notifications},
            "devices": devices,
            "email_configured": get_settings().email_configured,
            "timezones": timezone_names(),
            "notice": NOTICES.get(request.query_params.get("ok", "")),
            "two_step": two_step_context(user),
            "new_codes": new_codes,
        },
        status_code=status,
    )


@router.get("/account", response_model=None)
async def account_page(
    request: Request, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)
) -> Response:
    return await _page(request, db, user)


@router.post("/account/profile", response_model=None)
async def account_profile(
    request: Request,
    display_name: str = Form("", max_length=200),
    timezone: str = Form("", max_length=64),
    email_notifications: str = Form(""),
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    ratelimit.enforce(f"account_profile:{user.id}", 30, 3600)
    name = " ".join(display_name.split())
    tz = timezone.strip()
    wants_email = email_notifications == "on"
    errors: dict[str, str] = {}
    if not name:
        errors["display_name"] = "Please enter your name."
    elif len(name) > 100:
        errors["display_name"] = "Please keep your name under 100 characters."
    if not valid_timezone(tz):
        errors["timezone"] = "Please choose a valid time zone, for example Asia/Dhaka."
    if errors:
        values = {"display_name": display_name, "timezone": timezone, "email_notifications": wants_email}
        return await _page(request, db, user, errors=errors, values=values, status=422)
    changed = [
        field for field, old, new in (("name", user.display_name, name), ("timezone", user.timezone, tz),
                                      ("email", user.email_notifications, wants_email)) if old != new
    ]
    user.display_name, user.timezone, user.email_notifications = name, tz, wants_email
    if changed:
        await audit.log(db, "account.profile", actor=user.id, target_type="user", target_id=user.id, request=request,
                        details={"changed": ", ".join(changed)})
    await db.commit()
    return RedirectResponse("/account?ok=profile", status_code=303)


@router.post("/account/password", response_model=None)
async def account_password(
    request: Request,
    current_password: str = Form("", max_length=500),
    new_password: str = Form("", max_length=500),
    confirm_password: str = Form("", max_length=500),
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    # Guessing the current password here is as slow as at the login page.
    ratelimit.enforce(f"account_password:{user.id}", 10, 3600)
    problem = _password_problem(user, current_password, new_password, confirm_password)
    if problem is not None and problem[0] == "current_password":
        await audit.log(db, "account.password_failed", actor=user.id, target_type="user", target_id=user.id,
                        request=request)
        await db.commit()
    errors = dict([problem]) if problem else {}
    if errors:
        return await _page(request, db, user, errors=errors, status=422)
    user.password_hash = hash_password(new_password)
    await _sign_out_others(request, db, user)
    await audit.log(db, "account.password", actor=user.id, target_type="user", target_id=user.id, request=request)
    await db.commit()
    return RedirectResponse("/account?ok=changed", status_code=303)


def _password_problem(user: User, current: str, new: str, confirm: str) -> tuple[str, str] | None:
    """(form field, message) for the first thing wrong with a password change, or None."""
    if not verify_password(user.password_hash, current):
        return ("current_password", "Your current password is not correct.")
    if message := validate_new_password(new):
        return ("new_password", message)
    if new != confirm:
        return ("confirm_password", "The two new passwords are not the same.")
    if new == current:
        return ("new_password", "Please choose a password different from the current one.")
    return None


async def _sign_out_others(request: Request, db: AsyncSession, user: User) -> int:
    current = await resolve_session(request, db)
    stmt = delete(Session).where(Session.user_id == user.id)
    if current is not None:
        stmt = stmt.where(Session.id != current.id)
    result = await db.execute(stmt)
    return int(getattr(result, "rowcount", 0) or 0)


@router.post("/account/sign-out-others", response_model=None)
async def account_sign_out_others(
    request: Request, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)
) -> Response:
    removed = await _sign_out_others(request, db, user)
    await audit.log(db, "account.sign_out_others", actor=user.id, target_type="user", target_id=user.id,
                    request=request, details={"devices": removed})
    await db.commit()
    return RedirectResponse("/account?ok=devices", status_code=303)


# ----------------------------------------------------------------------------- two-step sign-in


async def _check_password(request: Request, db: AsyncSession, user: User, password: str) -> bool:
    ratelimit.enforce(f"account_password:{user.id}", 10, 3600)
    if verify_password(user.password_hash, password):
        return True
    await audit.log(db, "account.password_failed", actor=user.id, target_type="user", target_id=user.id,
                    request=request)
    await db.commit()
    return False


NOT_CONFIRMED = {"two_step_check": "Your password is not correct."}


@router.post("/account/two-step/start", response_model=None)
async def two_step_start(
    request: Request, password: str = Form("", max_length=500),
    user: User = Depends(current_user), db: AsyncSession = Depends(get_db),
) -> Response:
    # The password is asked again so a borrowed, signed-in browser cannot lock the owner out.
    if not await _check_password(request, db, user, password):
        return await _page(request, db, user, errors=NOT_CONFIRMED, status=422)
    if user.totp_enabled_at is None:
        user.totp_secret = totp.seal(user.id, totp.new_secret())
        await db.commit()
    return RedirectResponse("/account#two-step", status_code=303)


@router.post("/account/two-step/confirm", response_model=None)
async def two_step_confirm(
    request: Request, code: str = Form("", max_length=40),
    user: User = Depends(current_user), db: AsyncSession = Depends(get_db),
) -> Response:
    ratelimit.enforce(f"two_step_confirm:{user.id}", 10, 900)
    secret = totp.unseal(user.id, user.totp_secret)
    if user.totp_enabled_at is not None or secret is None:
        return RedirectResponse("/account#two-step", status_code=303)
    step = totp.verify(secret, code, None)
    if step is None:
        errors = {"two_step_code": "That code is not right. Type the 6 digits the app shows now (they change every 30 seconds)."}
        return await _page(request, db, user, errors=errors, status=422)
    codes = totp.new_recovery_codes()
    user.totp_enabled_at, user.totp_last_step = utcnow(), step
    user.recovery_codes = [totp.hash_recovery_code(c) for c in codes]
    await audit.log(db, "account.two_step_on", actor=user.id, target_type="user", target_id=user.id, request=request)
    await db.commit()
    # Shown once only: the page is not cached and the codes are never stored in readable form.
    return await _page(request, db, user, new_codes=codes)


@router.post("/account/two-step/cancel", response_model=None)
async def two_step_cancel(user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> Response:
    if user.totp_enabled_at is None:
        user.totp_secret = None
        await db.commit()
    return RedirectResponse("/account?ok=two_step_cancelled#two-step", status_code=303)


@router.post("/account/two-step/recovery-codes", response_model=None)
async def two_step_new_codes(
    request: Request, password: str = Form("", max_length=500),
    user: User = Depends(current_user), db: AsyncSession = Depends(get_db),
) -> Response:
    if user.totp_enabled_at is None:
        return RedirectResponse("/account#two-step", status_code=303)
    if not await _check_password(request, db, user, password):
        return await _page(request, db, user, errors=NOT_CONFIRMED, status=422)
    codes = totp.new_recovery_codes()
    user.recovery_codes = [totp.hash_recovery_code(c) for c in codes]
    await audit.log(db, "account.recovery_codes", actor=user.id, target_type="user", target_id=user.id,
                    request=request)
    await db.commit()
    return await _page(request, db, user, new_codes=codes)


@router.post("/account/two-step/off", response_model=None)
async def two_step_off(
    request: Request, password: str = Form("", max_length=500),
    user: User = Depends(current_user), db: AsyncSession = Depends(get_db),
) -> Response:
    if not await _check_password(request, db, user, password):
        return await _page(request, db, user, errors=NOT_CONFIRMED, status=422)
    turn_off_two_step(user)
    await audit.log(db, "account.two_step_off", actor=user.id, target_type="user", target_id=user.id, request=request)
    await db.commit()
    return RedirectResponse("/account?ok=two_step_off#two-step", status_code=303)


def turn_off_two_step(user: User) -> None:
    user.totp_secret = None
    user.totp_enabled_at = None
    user.totp_last_step = None
    user.recovery_codes = None
