"""Small in-memory sliding-window rate limiter (per process; fine for one free instance)."""
from __future__ import annotations

import ipaddress
import logging
import time
from collections import defaultdict, deque
from collections.abc import Callable

from fastapi import HTTPException, Request

_buckets: dict[str, deque[float]] = defaultdict(deque)
_clock: Callable[[], float] = time.monotonic
_MAX_KEYS = 10_000  # memory guard: forgotten keys are pruned once there are this many
_LONGEST_WINDOW_SECONDS = 3600  # the longest window any limit in the app uses
log = logging.getLogger("app")
_logged_ip_source = False


def hit(key: str, limit: int, window_seconds: int) -> bool:
    """Record an event; return False when the limit is exceeded."""
    now = _clock()
    if len(_buckets) >= _MAX_KEYS:
        _prune(now)
    q = _buckets[key]
    while q and q[0] <= now - window_seconds:
        q.popleft()
    if len(q) >= limit:
        return False
    q.append(now)
    return True


def _prune(now: float) -> None:
    for key in [k for k, q in _buckets.items() if not q or q[-1] <= now - _LONGEST_WINDOW_SECONDS]:
        del _buckets[key]


def reset_all() -> None:
    _buckets.clear()


def set_clock(fn: Callable[[], float] | None) -> None:
    global _clock
    _clock = fn or time.monotonic


def client_ip(request: Request) -> str:
    """The visitor's IP address for rate limits, sessions and the audit log.

    uvicorn runs with --proxy-headers --forwarded-allow-ips='*' on Render, which makes
    request.client the LEFT-most X-Forwarded-For entry - a value the visitor can write
    themselves, so a fake header used to give every request a fresh rate-limit bucket.
    Cloudflare's CF-Connecting-IP is set by Cloudflare itself and is preferred when present.
    """
    _log_ip_source_once(request)
    connecting = request.headers.get("cf-connecting-ip", "").strip()
    if connecting:
        try:
            return str(ipaddress.ip_address(connecting))
        except ValueError:
            pass
    return request.client.host if request.client else "unknown"


def _log_ip_source_once(request: Request) -> None:
    # Header names and counts only (no addresses): enough to confirm in Render's logs which
    # header carries the real visitor address.
    global _logged_ip_source
    if _logged_ip_source:
        return
    _logged_ip_source = True
    forwarded = request.headers.get("x-forwarded-for", "")
    log.info(
        "client ip source: cf-connecting-ip present=%s, x-forwarded-for entries=%d",
        "cf-connecting-ip" in request.headers,
        len([h for h in forwarded.split(",") if h.strip()]),
    )


def enforce(key: str, limit: int, window_seconds: int) -> None:
    if not hit(key, limit, window_seconds):
        raise HTTPException(status_code=429, detail="Too many requests. Please wait a moment.")


def limit_by_ip(name: str, limit: int, window_seconds: int) -> Callable[[Request], None]:
    def dependency(request: Request) -> None:
        enforce(f"{name}:ip:{client_ip(request)}", limit, window_seconds)

    return dependency
