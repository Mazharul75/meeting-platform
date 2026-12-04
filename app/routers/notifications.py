"""The notifications page behind the bell in the top bar."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.deps import current_user
from app.models import User
from app.services import notifications
from app.templating import templates

router = APIRouter()


@router.get("/notifications", response_model=None)
async def notifications_page(
    request: Request, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)
) -> Response:
    """Shows the newest notifications; opening the page marks them as read."""
    items = await notifications.latest(db, user.id)
    unread = {n.id for n in items if n.read_at is None}
    await notifications.mark_all_read(db, user.id)
    await db.commit()
    request.state.unread_notifications = 0
    return templates.TemplateResponse(request, "notifications.html", {"items": items, "unread": unread})
