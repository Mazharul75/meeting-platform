"""Authenticator-app codes (RFC 6238), the encrypted secret and recovery codes."""
from __future__ import annotations

import base64
import uuid
from datetime import date

import pytest

from app.config import get_settings
from app.security import totp
from app.services import usage

# RFC 6238 appendix B: the SHA-1 secret is the ASCII text "12345678901234567890".
RFC_SECRET = base64.b32encode(b"12345678901234567890").decode()


@pytest.mark.parametrize(("unix_time", "code"), [(59, "287082"), (1111111109, "081804"), (1234567890, "005924"),
                                                 (2000000000, "279037")])
def test_codes_match_the_rfc_test_vectors(unix_time, code):
    assert totp.code_at(RFC_SECRET, totp.current_step(unix_time)) == code


def test_verify_allows_one_step_of_clock_drift_and_refuses_replays():
    now = 1_700_000_000.0
    step = totp.current_step(now)
    current = totp.code_at(RFC_SECRET, step)
    assert totp.verify(RFC_SECRET, current, None, now) == step
    assert totp.verify(RFC_SECRET, f" {current[:3]} {current[3:]} ", None, now) == step  # spaces are fine
    assert totp.verify(RFC_SECRET, totp.code_at(RFC_SECRET, step - 1), None, now) == step - 1
    assert totp.verify(RFC_SECRET, totp.code_at(RFC_SECRET, step + 1), None, now) == step + 1
    assert totp.verify(RFC_SECRET, totp.code_at(RFC_SECRET, step - 2), None, now) is None  # too old
    assert totp.verify(RFC_SECRET, current, step, now) is None  # already used
    assert totp.verify(RFC_SECRET, current, step - 1, now) == step
    for bad in ("", "12345", "1234567", "abcdef", "12345a"):
        assert totp.verify(RFC_SECRET, bad, None, now) is None


def test_new_secrets_are_random_160_bit_base32():
    a, b = totp.new_secret(), totp.new_secret()
    assert a != b and len(base64.b32decode(a)) == 20


def test_secret_is_stored_encrypted_and_bound_to_the_user_and_key(monkeypatch):
    user, other = uuid.uuid4(), uuid.uuid4()
    secret = totp.new_secret()
    sealed = totp.seal(user, secret)
    assert secret not in sealed and sealed.startswith("v1:")
    assert totp.seal(user, secret) != sealed  # random nonce each time
    assert totp.unseal(user, sealed) == secret
    assert totp.unseal(other, sealed) is None  # copied onto another account: refused
    version, nonce, cipher, tag = sealed.split(":")
    flipped = f"{int(cipher[0], 16) ^ 1:x}" + cipher[1:]
    assert totp.unseal(user, f"{version}:{nonce}:{flipped}:{tag}") is None  # tampered
    for broken in (None, "", "v1:zz:zz:zz", "v2:" + sealed[3:], "nonsense"):
        assert totp.unseal(user, broken) is None
    monkeypatch.setattr(get_settings(), "secret_key", "another-secret-key-" + "x" * 40)
    assert totp.unseal(user, sealed) is None  # SECRET_KEY changed


def test_recovery_codes_are_readable_and_work_once():
    codes = totp.new_recovery_codes()
    assert len(codes) == 10 and len(set(codes)) == 10
    assert all(len(c) == 14 and c[4] == c[9] == "-" and not set(c) & set("01IO") for c in codes)
    hashes = [totp.hash_recovery_code(c) for c in codes]
    assert codes[0] not in "".join(hashes)
    left = totp.use_recovery_code(hashes, codes[3].lower().replace("-", " "))  # typed loosely
    assert left is not None and len(left) == 9
    assert totp.use_recovery_code(left, codes[3]) is None  # used up
    assert totp.use_recovery_code(None, codes[0]) is None


def test_setup_uri_and_qr_code():
    uri = totp.otpauth_uri("JBSWY3DPEHPK3PXP", "ana@csoft.com")
    assert uri.startswith("otpauth://totp/CSoft%20Meetings%3Aana%40csoft.com?secret=JBSWY3DPEHPK3PXP")
    assert "issuer=CSoft%20Meetings" in uri and "digits=6" in uri and "period=30" in uri
    svg = totp.qr_svg(uri)
    assert svg.startswith("<svg") and "<title>" in svg and "style=" not in svg  # passes the strict CSP
    assert totp.grouped("ABCDEFGHIJ") == "ABCD EFGH IJ"


def test_usage_weeks_start_on_monday_and_chart_scales():
    assert usage.week_start(date(2026, 12, 4)) == date(2026, 11, 30)  # a Friday -> its Monday
    weeks = [usage.Week(date(2026, 11, 2), 2, 1.5), usage.Week(date(2026, 11, 9), 4, 3.0), usage.Week(date(2026, 11, 16))]
    chart = usage.chart(weeks, width=300, height=100)
    bars = chart["bars"]
    assert isinstance(bars, list) and [b["count"] for b in bars] == [2, 4, 0]
    assert bars[1]["h"] == 100 - 28 - 16 and bars[0]["h"] == bars[1]["h"] / 2 and bars[2]["h"] == 0
    assert bars[1]["y"] == 16 and bars[0]["label"] == "02 Nov"
    assert usage.chart([])["bars"] == []
