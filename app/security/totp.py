"""Two-step sign-in with an authenticator app (TOTP, RFC 6238: 6 digits, 30 seconds, SHA-1).

Works with Google Authenticator, Microsoft Authenticator, Authy, 2FAS and others. Built on the
standard library only. The shared secret is stored encrypted: it is XORed with a keystream made
from SECRET_KEY, the user id and a random nonce (HMAC-SHA256), and an HMAC tag detects tampering
or a changed SECRET_KEY. A database copy alone therefore cannot produce codes.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import struct
import time
import uuid
from urllib.parse import quote

from app.config import get_settings

DIGITS = 6
STEP_SECONDS = 30
DRIFT_STEPS = 1  # accept the previous and next code too (phone clocks drift)
ISSUER = "CSoft Meetings"
RECOVERY_CODE_COUNT = 10
_RECOVERY_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O or 1/I, easy to read from paper


def new_secret() -> str:
    """A random 160-bit secret in base32 (what authenticator apps expect)."""
    return base64.b32encode(secrets.token_bytes(20)).decode()


def _key() -> bytes:
    return get_settings().secret_key.encode() or b"dev-only-insecure-key"


def _keystream(user_id: uuid.UUID, nonce: bytes, length: int) -> bytes:
    return hmac.new(_key(), b"totp-secret:" + user_id.bytes + nonce, hashlib.sha256).digest()[:length]


def seal(user_id: uuid.UUID, secret: str) -> str:
    raw = base64.b32decode(secret)
    nonce = secrets.token_bytes(16)
    cipher = bytes(a ^ b for a, b in zip(raw, _keystream(user_id, nonce, len(raw)), strict=True))
    tag = hmac.new(_key(), b"totp-tag:" + user_id.bytes + nonce + cipher, hashlib.sha256).hexdigest()[:32]
    return f"v1:{nonce.hex()}:{cipher.hex()}:{tag}"


def unseal(user_id: uuid.UUID, sealed: str | None) -> str | None:
    """The base32 secret, or None when missing, damaged or sealed with another SECRET_KEY."""
    try:
        version, nonce_hex, cipher_hex, tag = (sealed or "").split(":")
        nonce, cipher = bytes.fromhex(nonce_hex), bytes.fromhex(cipher_hex)
    except ValueError:
        return None
    expected = hmac.new(_key(), b"totp-tag:" + user_id.bytes + nonce + cipher, hashlib.sha256).hexdigest()[:32]
    if version != "v1" or not cipher or not hmac.compare_digest(expected, tag):
        return None
    raw = bytes(a ^ b for a, b in zip(cipher, _keystream(user_id, nonce, len(cipher)), strict=True))
    return base64.b32encode(raw).decode()


def code_at(secret: str, step: int) -> str:
    digest = hmac.new(base64.b32decode(secret), struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    number = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(number % 10**DIGITS).zfill(DIGITS)


def current_step(now: float | None = None) -> int:
    return int((time.time() if now is None else now) // STEP_SECONDS)


def clean_code(code: str) -> str:
    return "".join(ch for ch in code if not ch.isspace() and ch != "-")


def verify(secret: str, code: str, last_step: int | None, now: float | None = None) -> int | None:
    """The time step the code belongs to, or None. A step at or before `last_step` (a code that
    was already used) is refused, so a code seen over someone's shoulder cannot be replayed."""
    code = clean_code(code)
    if len(code) != DIGITS or not code.isdigit():
        return None
    step = current_step(now)
    for candidate in range(step - DRIFT_STEPS, step + DRIFT_STEPS + 1):
        if last_step is not None and candidate <= last_step:
            continue
        if hmac.compare_digest(code_at(secret, candidate), code):
            return candidate
    return None


def otpauth_uri(secret: str, account: str) -> str:
    label = quote(f"{ISSUER}:{account}")
    return f"otpauth://totp/{label}?secret={secret}&issuer={quote(ISSUER)}&digits={DIGITS}&period={STEP_SECONDS}"


def qr_svg(uri: str) -> str:
    """The setup QR code as inline SVG (attributes only, so it passes the strict CSP)."""
    import segno  # imported here: only the set-up page needs it

    return str(segno.make(uri, error="m").svg_inline(scale=5, border=2, title="QR code for your authenticator app"))


def grouped(secret: str) -> str:
    """The secret in groups of four, for typing it into an app by hand."""
    return " ".join(secret[i:i + 4] for i in range(0, len(secret), 4))


def new_recovery_codes() -> list[str]:
    """Ten one-time codes like "K7QX-M2PA-9RTD" (60 bits each)."""
    codes = []
    for _ in range(RECOVERY_CODE_COUNT):
        chars = "".join(secrets.choice(_RECOVERY_ALPHABET) for _ in range(12))
        codes.append(f"{chars[:4]}-{chars[4:8]}-{chars[8:]}")
    return codes


def hash_recovery_code(code: str) -> str:
    # Random, high-entropy codes: a keyed fast hash is enough (no password-style stretching needed).
    normalised = clean_code(code).upper()
    return hmac.new(_key(), b"recovery:" + normalised.encode(), hashlib.sha256).hexdigest()


def use_recovery_code(hashes: list[str] | None, code: str) -> list[str] | None:
    """The remaining hashes after using `code`, or None when it is not one of them."""
    wanted = hash_recovery_code(code)
    remaining = list(hashes or [])
    for stored in remaining:
        if hmac.compare_digest(stored, wanted):
            remaining.remove(stored)
            return remaining
    return None
