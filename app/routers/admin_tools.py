"""Admin tools beyond accounts: the transcript vocabulary, usage numbers, a system status page and
the audit log."""
from __future__ import annotations

import csv
import io
import os
import platform
import time
from typing import Any

import httpx
from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.clock import utcnow
from app.config import get_settings
from app.db import get_db
from app.deps import admin_user
from app.models import AuditLog, Meeting, Recording, User
from app.security import ratelimit
from app.services import audit, mailer, usage, vocabulary, worker_registry
from app.services import meetings as meeting_svc
from app.services.transcript_tools import parse_vocabulary
from app.templating import templates

router = APIRouter(prefix="/admin")

AUDIT_PAGE_SIZE = 50
AUDIT_CSV_LIMIT = 5_000


# ----------------------------------------------------------------------------- vocabulary


async def _vocabulary_page(
    request: Request, text_value: str, problems: list[str], notice: str | None, status: int = 200
) -> Response:
    parsed, _ = parse_vocabulary(text_value)
    return templates.TemplateResponse(
        request,
        "admin_vocabulary.html",
        {
            "admin_tab": "vocabulary",
            "text_value": text_value,
            "example": vocabulary.EXAMPLE,
            "problems": problems,
            "notice": notice,
            "corrections": parsed.corrections,
            "terms": parsed.terms,
        },
        status_code=status,
    )


@router.get("/vocabulary", response_model=None)
async def vocabulary_page(
    request: Request, admin: User = Depends(admin_user), db: AsyncSession = Depends(get_db)
) -> Response:
    return await _vocabulary_page(request, await vocabulary.load_text(db), [], None)


@router.post("/vocabulary", response_model=None)
async def vocabulary_save(
    request: Request,
    rules: str = Form("", max_length=vocabulary.MAX_TEXT),
    admin: User = Depends(admin_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    ratelimit.enforce(f"admin_vocabulary:{admin.id}", 30, 3600)
    parsed, problems = parse_vocabulary(rules)
    if problems:
        return await _vocabulary_page(request, rules, problems, None, status=422)
    await vocabulary.save_text(db, rules)
    await audit.log(
        db, "admin.vocabulary", actor=admin.id, request=request,
        details={"corrections": len(parsed.corrections), "terms": len(parsed.terms)},
    )
    await db.commit()
    return await _vocabulary_page(
        request, rules, [], "Saved. New transcripts use these rules (press Regenerate to apply them to an old one)."
    )


# ----------------------------------------------------------------------------- system status


async def _database_check(db: AsyncSession) -> dict[str, Any]:
    started = time.perf_counter()
    try:
        await db.execute(text("SELECT 1"))
        revision = None
        try:
            revision = (await db.execute(text("SELECT version_num FROM alembic_version"))).scalar_one_or_none()
        except Exception:  # the table only exists on migrated databases (not in tests)
            await db.rollback()
        return {"ok": True, "ms": round((time.perf_counter() - started) * 1000), "revision": revision}
    except Exception:
        await db.rollback()
        return {"ok": False, "ms": None, "revision": None}


async def _worker_check(db: AsyncSession) -> dict[str, Any]:
    configured = worker_registry.worker_configured()
    url = await worker_registry.current_url(db)
    info: dict[str, Any] = {"configured": configured, "host": worker_registry.worker_host(url) if url else "",
                            "reachable": None, "model": "", "jobs_waiting": ""}
    if not url:
        return info
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            resp = await client.get(url.rstrip("/") + "/healthz")
        body = resp.json() if resp.status_code == 200 else {}
        info.update(reachable=resp.status_code == 200, model=str(body.get("model", "")),
                    jobs_waiting=str(body.get("jobs_waiting", "")))
    except (httpx.HTTPError, ValueError):
        info["reachable"] = False
    return info


@router.get("/system", response_model=None)
async def system_page(
    request: Request, admin: User = Depends(admin_user), db: AsyncSession = Depends(get_db)
) -> Response:
    ratelimit.enforce(f"admin_system:{admin.id}", 60, 60)
    return await _system_page(request, db)


@router.post("/system/test-email", response_model=None)
async def system_test_email(
    request: Request, admin: User = Depends(admin_user), db: AsyncSession = Depends(get_db)
) -> Response:
    """Sends one email to the admin themselves, to check the SMTP settings."""
    ratelimit.enforce(f"admin_test_email:{admin.id}", 5, 3600)
    try:
        await mailer.send_test(admin.email, admin.display_name)
        result = {"ok": True, "text": f"A test email was sent to {admin.email}. Check the inbox (and the spam folder)."}
    except mailer.EmailError as exc:
        result = {"ok": False, "text": str(exc)}
    await audit.log(db, "admin.test_email", actor=admin.id, request=request, details={"ok": result["ok"]})
    await db.commit()
    return await _system_page(request, db, email_result=result)


async def _system_page(request: Request, db: AsyncSession, email_result: dict[str, Any] | None = None) -> Response:
    settings = get_settings()
    used = await meeting_svc.storage_used_bytes(db)
    counts = {
        "users": await db.scalar(select(func.count()).select_from(User).where(User.is_active.is_(True))) or 0,
        "meetings": await db.scalar(select(func.count()).select_from(Meeting)) or 0,
        "recordings": await db.scalar(select(func.count()).select_from(Recording)) or 0,
        "transcripts": await db.scalar(
            select(func.count()).select_from(Recording).where(Recording.transcript_status == "ready")
        ) or 0,
    }
    commit = os.environ.get("RENDER_GIT_COMMIT", "")[:7]
    return templates.TemplateResponse(
        request,
        "admin_system.html",
        {
            "admin_tab": "system",
            "database": await _database_check(db),
            "worker": await _worker_check(db),
            "storage": {"used": used, "quota": settings.storage_quota_bytes,
                        "percent": min(100, round(used * 100 / settings.storage_quota_bytes)) if settings.storage_quota_bytes else 0},
            "counts": counts,
            "app": {"env": settings.app_env, "version": commit or "local build", "python": platform.python_version(),
                    "video": bool(settings.livekit_url and settings.livekit_api_key),
                    "errors": bool(settings.sentry_dsn), "retention_days": settings.recording_retention_days},
            "email": {"configured": settings.email_configured, "method": settings.email_method,
                      "sender": settings.email_from, "result": email_result},
            "checked_at": utcnow(),
        },
    )


# ----------------------------------------------------------------------------- usage


def _period(days: int) -> int:
    return days if days in usage.PERIODS else usage.PERIODS[0]


@router.get("/usage", response_model=None)
async def usage_page(
    request: Request, days: int = Query(30), admin: User = Depends(admin_user), db: AsyncSession = Depends(get_db)
) -> Response:
    ratelimit.enforce(f"admin_usage:{admin.id}", 60, 60)
    numbers = await usage.compute(db, _period(days), admin.timezone)
    return templates.TemplateResponse(
        request, "admin_usage.html",
        {"admin_tab": "usage", "u": numbers, "chart": usage.chart(numbers.weeks), "periods": usage.PERIODS},
    )


@router.get("/usage.csv", response_model=None)
async def usage_csv(
    request: Request, days: int = Query(30), admin: User = Depends(admin_user), db: AsyncSession = Depends(get_db)
) -> Response:
    ratelimit.enforce(f"admin_usage:{admin.id}", 60, 60)
    period = _period(days)
    numbers = await usage.compute(db, period, admin.timezone)
    await audit.log(db, "admin.usage_export", actor=admin.id, request=request, details={"days": period})
    await db.commit()
    return Response(
        usage.to_csv(numbers), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="csoft-meetings-usage-{period}-days.csv"'},
    )


# ----------------------------------------------------------------------------- audit log


def _audit_stmt(action: str):  # type: ignore[no-untyped-def]
    stmt = select(AuditLog, User.display_name).outerjoin(User, User.id == AuditLog.actor_user_id)
    if action:
        stmt = stmt.where(AuditLog.action.startswith(action, autoescape=True))
    return stmt.order_by(AuditLog.at.desc())


def _details(details: dict[str, Any] | None) -> str:
    if not details:
        return ""
    return ", ".join(f"{k}: {v}" for k, v in details.items())[:200]


@router.get("/audit", response_model=None)
async def audit_page(
    request: Request,
    action: str = Query("", max_length=60),
    page: int = Query(1, ge=1, le=10_000),
    admin: User = Depends(admin_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    action = action.strip()
    rows = (
        await db.execute(_audit_stmt(action).offset((page - 1) * AUDIT_PAGE_SIZE).limit(AUDIT_PAGE_SIZE + 1))
    ).all()
    actions = (await db.execute(select(AuditLog.action).distinct().order_by(AuditLog.action))).scalars().all()
    groups = sorted({a.split(".")[0] for a in actions})
    return templates.TemplateResponse(
        request,
        "admin_audit.html",
        {
            "admin_tab": "audit",
            "entries": [{"entry": e, "actor": name, "details": _details(e.details)} for e, name in rows[:AUDIT_PAGE_SIZE]],
            "has_more": len(rows) > AUDIT_PAGE_SIZE,
            "page": page,
            "action": action,
            "groups": groups,
            "tz": admin.timezone,
        },
    )


def _csv_cell(value: object) -> str:
    text_value = "" if value is None else str(value)
    # Spreadsheet formula injection: a cell starting with = + - @ would run as a formula.
    return "'" + text_value if text_value[:1] in ("=", "+", "-", "@", "\t", "\r") else text_value


@router.get("/audit.csv", response_model=None)
async def audit_csv(
    request: Request,
    action: str = Query("", max_length=60),
    admin: User = Depends(admin_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    ratelimit.enforce(f"admin_audit_csv:{admin.id}", 10, 3600)
    rows = (await db.execute(_audit_stmt(action.strip()).limit(AUDIT_CSV_LIMIT))).all()
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["time_utc", "actor", "action", "target_type", "target_id", "ip", "details"])
    for e, name in rows:
        writer.writerow([_csv_cell(v) for v in (e.at.isoformat(), name or "", e.action, e.target_type or "",
                                                e.target_id or "", e.ip or "", _details(e.details))])
    await audit.log(db, "admin.audit_export", actor=admin.id, request=request, details={"rows": len(rows)})
    await db.commit()
    return Response(
        "﻿" + out.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="audit-log.csv"'},
    )


@router.get("/", response_model=None)
async def admin_home(admin: User = Depends(admin_user)) -> Response:
    return RedirectResponse("/admin/users", status_code=303)
