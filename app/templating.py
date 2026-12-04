"""Jinja2 setup (auto-escaping stays on) and template helpers."""
from __future__ import annotations

import time
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import Request
from starlette.templating import Jinja2Templates

from app.config import get_settings
from app.security import csrf
from app.services.meetings import to_local

BASE_DIR = Path(__file__).parent

# Changes every time the process starts (i.e. every deploy). Appended to static asset URLs so a
# browser that cached an old theme.css or room.js under the same path fetches the new one instead
# of silently keeping the stale file - without this, a redesign like this one can look "broken"
# in a browser that visited the site before the update, purely from caching.
ASSET_VERSION = str(int(time.time()))


def static_url(path: str) -> str:
    return f"/static/{path.lstrip('/')}?v={ASSET_VERSION}"


FLASH = {
    "created": "Done - the account was created.",
    "pw_changed": "The password was changed and the user was signed out everywhere.",
    "two_step_off": "Two-step sign-in was turned off for that account, and they were signed out everywhere.",
    "deactivated": "The account was deactivated.",
    "activated": "The account was activated.",
    "meeting_created": "Your meeting was scheduled.",
    "cancelled": "The meeting was cancelled.",
    "invited": "Staff were invited.",
    "revoked": "The guest link was revoked.",
    "settings_saved": "Saved.",
    "series_cancelled": "This meeting and the later meetings in its series were cancelled.",
}


def _context(request: Request) -> dict[str, Any]:
    return {
        "flash": FLASH.get(request.query_params.get("ok", "")),
        "csrf_token": csrf.token_for_request(request),
        "current_user": getattr(request.state, "user", None),
        "unread_notifications": getattr(request.state, "unread_notifications", 0),
        "app_env": get_settings().app_env,
    }


templates = Jinja2Templates(directory=str(BASE_DIR / "templates"), context_processors=[_context])


def fmt_dt(value: datetime | None, tz_name: str = "UTC", with_zone: bool = True) -> str:
    if value is None:
        return "-"
    local = to_local(value, tz_name)
    text = local.strftime("%a %d %b %Y, %H:%M")
    return f"{text} ({tz_name})" if with_zone else text


def fmt_duration(ms: int | None) -> str:
    total = int((ms or 0) / 1000)
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def fmt_bytes(n: int | None) -> str:
    size = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


_RECORDING_STATUS = {
    "recording": "Recording",
    "uploading": "Saving…",
    "ready": "Ready",
    "partial": "Partly saved",
    "failed": "Failed",
}


def recording_status(status: str) -> str:
    """Readable label for a recording's status column."""
    return _RECORDING_STATUS.get(status, status.capitalize())


def fmt_time(value: datetime | None, tz_name: str = "UTC") -> str:
    """Just the local time of day, e.g. "14:30"."""
    return "" if value is None else to_local(value, tz_name).strftime("%H:%M")


def fmt_clock(seconds: float | None) -> str:
    """Seconds as a video-player time: m:ss, or h:mm:ss from one hour."""
    total = max(0, int(seconds or 0))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


templates.env.filters["dt"] = fmt_dt
templates.env.filters["clock"] = fmt_clock
templates.env.filters["time"] = fmt_time
templates.env.filters["recording_status"] = recording_status
templates.env.filters["duration"] = fmt_duration
templates.env.filters["filesize"] = fmt_bytes
templates.env.globals["static"] = static_url
