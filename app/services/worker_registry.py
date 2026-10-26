"""Where the transcription worker can be reached right now.

A free Cloudflare quick tunnel gets a new random address every time the worker's PC or the
tunnel restarts. Instead of someone updating Render by hand each time, the worker reports its
current address (authenticated with the shared worker token) and it is kept in the database.
TRANSCRIPTION_WORKER_URL in the environment is the fallback until the first report arrives.

Recording audio and the worker token are sent to whatever address is stored here, so only an
https address on an allowed tunnel domain is ever accepted - never an IP address, port or path.
"""
from __future__ import annotations

import hmac
import ipaddress
from datetime import timedelta
from urllib.parse import urlparse

from sqlalchemy.ext.asyncio import AsyncSession

from app.clock import utcnow
from app.config import get_settings
from app.models import AppSetting

URL_KEY = "transcription_worker_url"
MAX_URL_LENGTH = 200
# The worker re-reports every 6 hours; an address not refreshed for longer is treated as gone.
STALE_AFTER = timedelta(hours=7)


def worker_configured() -> bool:
    """A worker is in use only while a token is set - clearing it switches back to the built-in model."""
    return bool(get_settings().transcription_worker_token)


def token_matches(supplied: str) -> bool:
    expected = get_settings().transcription_worker_token
    return bool(expected) and hmac.compare_digest(supplied.encode(), expected.encode())


def _allowed_host(host: str) -> bool:
    suffixes = [s.strip().lower() for s in get_settings().transcription_worker_hosts.split(",") if s.strip()]
    return any(host == s.lstrip(".") or host.endswith("." + s.lstrip(".")) for s in suffixes)


def valid_worker_url(url: str) -> bool:
    """Only a bare https origin on an allowed tunnel domain - no IP, port, credentials or path."""
    if len(url) > MAX_URL_LENGTH:
        return False
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not host or parsed.netloc.lower() != host:
        return False  # netloc == hostname rules out ports, credentials and parser disagreements
    if parsed.path not in ("", "/") or parsed.params or parsed.query or parsed.fragment:
        return False
    try:
        ipaddress.ip_address(host.strip("[]"))
        return False
    except ValueError:
        pass
    return _allowed_host(host)


def worker_host(url: str) -> str:
    return (urlparse(url).hostname or "").lower()


async def current_url(db: AsyncSession) -> str:
    """The worker address to use now, or "" when there is none (no token, nothing fresh)."""
    if not worker_configured():
        return ""
    row = await db.get(AppSetting, URL_KEY)
    if row is not None and utcnow() - row.updated_at < STALE_AFTER and valid_worker_url(row.value):
        return row.value
    fallback = get_settings().transcription_worker_url.rstrip("/")
    return fallback if valid_worker_url(fallback) else ""


async def save_url(db: AsyncSession, url: str) -> bool:
    """Stores the address and marks it fresh; returns True when the address changed."""
    url = url.rstrip("/")
    row = await db.get(AppSetting, URL_KEY)
    if row is None:
        db.add(AppSetting(key=URL_KEY, value=url, updated_at=utcnow()))
        return True
    changed = row.value != url
    row.value = url
    row.updated_at = utcnow()  # a re-report of the same address still proves the worker is alive
    return changed
