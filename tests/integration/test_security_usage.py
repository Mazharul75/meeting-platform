"""Two-step sign-in, "forgot password" links by email and the admin usage page."""
from __future__ import annotations

import re
import time
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app import clock
from app.config import get_settings
from app.models import Attendance, AuditLog, PasswordReset, Recording
from app.models import Session as DbSession
from app.routers import auth
from app.security import totp
from app.services import mailer
from tests.conftest import PASSWORD, csrf_of, login

NEW_PASSWORD = "a brand new passphrase"
STEP = 60_000_000  # a fixed authenticator time step for these tests


@pytest.fixture
def fixed_step(monkeypatch):
    """Freezes the authenticator clock; `fixed_step.now` can be moved on."""
    class Clock:
        now = STEP

    monkeypatch.setattr(totp, "current_step", lambda now=None: Clock.now)
    return Clock


@pytest.fixture
def outbox(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "smtp_host", "smtp.example.com")
    monkeypatch.setattr(settings, "email_from", "CSoft Meetings <meetings@example.com>")
    sent: list = []
    monkeypatch.setattr(mailer, "send", lambda _settings, messages: sent.extend(messages))
    return sent


async def _actions(session, prefix):
    rows = await session.execute(select(AuditLog.action).where(AuditLog.action.startswith(prefix)).order_by(AuditLog.at))
    return list(rows.scalars())


async def _turn_on(c, session, user):
    """Runs the set-up on the account page; returns (secret, recovery codes)."""
    assert (await c.post("/account/two-step/start", data={"csrf_token": c.csrf, "password": PASSWORD})).status_code == 303
    await session.refresh(user)
    secret = totp.unseal(user.id, user.totp_secret)
    assert secret
    done = await c.post("/account/two-step/confirm", data={"csrf_token": c.csrf, "code": totp.code_at(secret, STEP)})
    assert done.status_code == 200
    codes = re.findall(r"<li>([A-Z2-9]{4}-[A-Z2-9]{4}-[A-Z2-9]{4})</li>", done.text)
    return secret, codes


# ------------------------------------------------------------------------------- two-step sign-in


async def test_setting_up_two_step_sign_in(login_as, make_user, session, fixed_step):
    user = await make_user("ana@x.com")
    c = await login_as(user)
    page = await c.get("/account")
    assert "Set up two-step sign-in" in page.text and '<span class="pill pill-partial">Off</span>' in page.text
    wrong = await c.post("/account/two-step/start", data={"csrf_token": c.csrf, "password": "not my password"})
    assert wrong.status_code == 422 and "Your password is not correct." in wrong.text
    await session.refresh(user)
    assert user.totp_secret is None

    assert (await c.post("/account/two-step/start", data={"csrf_token": c.csrf, "password": PASSWORD})).status_code == 303
    setup = await c.get("/account")
    await session.refresh(user)
    secret = totp.unseal(user.id, user.totp_secret)
    assert secret and secret not in (user.totp_secret or "")  # stored encrypted
    assert "<svg" in setup.text and "QR code for your authenticator app" in setup.text
    assert totp.grouped(secret) in setup.text and user.totp_enabled_at is None  # not on until confirmed

    bad = await c.post("/account/two-step/confirm", data={"csrf_token": c.csrf, "code": "000000"})
    assert bad.status_code == 422 and "That code is not right" in bad.text
    done = await c.post("/account/two-step/confirm", data={"csrf_token": c.csrf, "code": totp.code_at(secret, STEP)})
    codes = re.findall(r"<li>([A-Z2-9]{4}-[A-Z2-9]{4}-[A-Z2-9]{4})</li>", done.text)
    assert done.status_code == 200 and len(codes) == 10 and "shown only this once" in done.text
    assert done.headers["cache-control"] == "no-store"
    await session.refresh(user)
    assert user.totp_enabled_at is not None and user.totp_last_step == STEP and len(user.recovery_codes or []) == 10
    assert not set(codes) & set(user.recovery_codes or [])  # only hashes are kept
    again = await c.get("/account")
    assert "10 recovery code(s) left" in again.text and codes[0] not in again.text
    assert await _actions(session, "account.two_step") == ["account.two_step_on"]


async def test_cancel_set_up(login_as, make_user, session):
    user = await make_user("ana@x.com")
    c = await login_as(user)
    await c.post("/account/two-step/start", data={"csrf_token": c.csrf, "password": PASSWORD})
    r = await c.post("/account/two-step/cancel", data={"csrf_token": c.csrf})
    assert r.status_code == 303
    await session.refresh(user)
    assert user.totp_secret is None and user.totp_enabled_at is None


async def test_sign_in_asks_for_the_code_and_refuses_reuse(login_as, make_user, make_client, session, fixed_step):
    user = await make_user("ana@x.com")
    secret, _codes = await _turn_on(await login_as(user), session, user)

    async with make_client() as c:
        r = await login(c, "ana@x.com")
        assert r.status_code == 303 and r.headers["location"] == "/login/verify"
        assert "session" not in c.cookies and auth.two_step_cookie_name() in c.cookies
        assert (await c.get("/")).status_code in (302, 303)  # not signed in yet
        form = await c.get("/login/verify")
        assert form.status_code == 200 and 'autocomplete="one-time-code"' in form.text
        token = await csrf_of(c, "/login/verify")
        same_code = totp.code_at(secret, STEP)  # used while setting up: refused
        r = await c.post("/login/verify", data={"csrf_token": token, "code": same_code})
        assert r.status_code == 401 and "That code is not right" in r.text
        fixed_step.now = STEP + 1
        r = await c.post("/login/verify", data={"csrf_token": token, "code": totp.code_at(secret, STEP + 1)})
        assert r.status_code == 303 and r.headers["location"] == "/"
        assert (await c.get("/")).status_code == 200
        assert auth.two_step_cookie_name() not in c.cookies
    await session.refresh(user)
    assert user.totp_last_step == STEP + 1
    login_ok = (await session.execute(select(AuditLog).where(AuditLog.action == "login.ok"))).scalars().all()
    assert login_ok[-1].details == {"method": "authenticator"}
    assert "login.code_failed" in await _actions(session, "login.")


async def test_recovery_code_signs_in_once(login_as, make_user, make_client, session, fixed_step):
    user = await make_user("ana@x.com")
    _secret, codes = await _turn_on(await login_as(user), session, user)
    for attempt, expected in ((1, 303), (2, 401)):
        async with make_client() as c:
            await login(c, "ana@x.com")
            token = await csrf_of(c, "/login/verify")
            r = await c.post("/login/verify", data={"csrf_token": token, "code": codes[0].lower()})
            assert r.status_code == expected, attempt
    await session.refresh(user)
    assert len(user.recovery_codes or []) == 9


async def test_wrong_codes_lock_the_account(login_as, make_user, make_client, session, fixed_step):
    user = await make_user("ana@x.com")
    await _turn_on(await login_as(user), session, user)
    async with make_client() as c:
        await login(c, "ana@x.com")
        token = await csrf_of(c, "/login/verify")
        for _ in range(5):
            await c.post("/login/verify", data={"csrf_token": token, "code": "123456"})
        r = await c.post("/login/verify", data={"csrf_token": token, "code": "123456"})
        assert r.status_code == 303 and r.headers["location"] == "/login"
    await session.refresh(user)
    assert user.locked_until is not None
    assert "login.locked" in await _actions(session, "login.") and "login.blocked" in await _actions(session, "login.")


async def test_half_done_sign_in_expires_and_is_bound_to_the_password(make_user, make_client, session, fixed_step,
                                                                     login_as):
    user = await make_user("ana@x.com")
    await _turn_on(await login_as(user), session, user)
    async with make_client() as c:
        c.cookies.set(auth.two_step_cookie_name(), auth.two_step_token(user, now=time.time() - 400))
        r = await c.get("/login/verify")
        assert r.status_code == 303 and r.headers["location"] == "/login?ok=expired"
        assert "took too long" in (await c.get("/login?ok=expired")).text
        c.cookies.set(auth.two_step_cookie_name(), auth.two_step_token(user))
        assert (await c.get("/login/verify")).status_code == 200
        user.password_hash = "changed"  # e.g. reset meanwhile: the half-done sign-in stops working
        await session.commit()
        assert (await c.get("/login/verify")).status_code == 303
        c.cookies.set(auth.two_step_cookie_name(), "garbage.value.here")
        assert (await c.get("/login/verify")).status_code == 303


async def test_turning_off_and_new_recovery_codes_need_the_password(login_as, make_user, session, fixed_step):
    user = await make_user("ana@x.com")
    c = await login_as(user)
    await _turn_on(c, session, user)
    r = await c.post("/account/two-step/recovery-codes", data={"csrf_token": c.csrf, "password": "wrong one!"})
    assert r.status_code == 422
    r = await c.post("/account/two-step/recovery-codes", data={"csrf_token": c.csrf, "password": PASSWORD})
    fresh = re.findall(r"<li>([A-Z2-9]{4}-[A-Z2-9]{4}-[A-Z2-9]{4})</li>", r.text)
    assert r.status_code == 200 and len(fresh) == 10
    await session.refresh(user)
    assert user.recovery_codes == [totp.hash_recovery_code(code) for code in fresh]
    assert (await c.post("/account/two-step/off", data={"csrf_token": c.csrf, "password": "nope"})).status_code == 422
    r = await c.post("/account/two-step/off", data={"csrf_token": c.csrf, "password": PASSWORD})
    assert r.status_code == 303
    await session.refresh(user)
    assert (user.totp_secret, user.totp_enabled_at, user.recovery_codes) == (None, None, None)
    assert await _actions(session, "account.two_step") == ["account.two_step_on", "account.two_step_off"]


async def test_admin_can_turn_two_step_off_for_someone(login_as, make_user, session, fixed_step):
    admin = await make_user("boss@x.com", role="admin")
    user = await make_user("ana@x.com")
    ana = await login_as(user)
    await _turn_on(ana, session, user)
    member = await login_as(await make_user("m@x.com"))
    assert (await member.post(f"/admin/users/{user.id}/two-step-off", data={"csrf_token": member.csrf})).status_code == 403
    boss = await login_as(admin)
    assert "Two-step on" in (await boss.get("/admin/users")).text
    r = await boss.post(f"/admin/users/{user.id}/two-step-off", data={"csrf_token": boss.csrf})
    assert r.status_code == 303 and r.headers["location"] == "/admin/users?ok=two_step_off"
    await session.refresh(user)
    assert user.totp_enabled_at is None and user.totp_secret is None
    assert (await ana.get("/account")).status_code in (302, 303)  # signed out everywhere
    assert "user.two_step_off" in await _actions(session, "user.")


# ------------------------------------------------------------------------------- forgot password


async def test_forgot_password_without_email_settings_points_to_an_admin(client, make_user, session):
    await make_user("ana@x.com")
    page = await client.get("/forgot-password")
    assert page.status_code == 200 and "ask an administrator" in page.text and 'name="email"' not in page.text
    assert 'href="/forgot-password"' in (await client.get("/login")).text
    token = await csrf_of(client, "/forgot-password")
    r = await client.post("/forgot-password", data={"csrf_token": token, "email": "ana@x.com"})
    assert r.status_code == 200
    assert (await session.execute(select(PasswordReset))).scalars().all() == []


async def test_forgot_password_link_by_email(client, make_user, login_as, session, outbox):
    user = await make_user("ana@x.com", name="Ana")
    user.email_notifications = False  # account emails are sent anyway
    user.failed_logins = 3
    await session.commit()
    old_device = await login_as(user)

    token = await csrf_of(client, "/forgot-password")
    unknown = await client.post("/forgot-password", data={"csrf_token": token, "email": "nobody@x.com"})
    known = await client.post("/forgot-password", data={"csrf_token": token, "email": " ANA@x.com "})
    assert unknown.status_code == known.status_code == 200
    message = "a link to choose a new password is on its way"
    assert message in unknown.text and message in known.text  # same answer: no account discovery
    await mailer.settle()
    assert len(outbox) == 1
    mail = outbox[0]
    assert mail["To"] == "Ana <ana@x.com>" and mail["Subject"] == "Reset your CSoft Meetings password"
    plain = mail.get_body(("plain",)).get_content()
    assert "account email" in plain and "Turn them off" not in plain
    link = re.search(r"http://testserver(/reset-password\?token=[\w-]+)", plain)
    assert link
    row = (await session.execute(select(PasswordReset))).scalar_one()
    assert link.group(1).split("=")[1] not in row.token_hash  # only the hash is stored

    form = await client.get(link.group(1))
    assert form.status_code == 200 and 'name="new_password"' in form.text
    secret = link.group(1).split("=")[1]
    data = {"csrf_token": token, "token": secret, "new_password": NEW_PASSWORD, "confirm_password": "different one!!"}
    assert (await client.post("/reset-password", data=data)).status_code == 422
    data["confirm_password"] = NEW_PASSWORD
    done = await client.post("/reset-password", data=data)
    assert done.status_code == 303 and done.headers["location"] == "/login?ok=reset"
    assert "Your password was changed" in (await client.get("/login?ok=reset")).text
    await session.refresh(user)
    assert user.failed_logins == 0
    assert (await old_device.get("/account")).status_code in (302, 303)  # signed out everywhere
    assert (await session.execute(select(DbSession).where(DbSession.user_id == user.id))).scalars().all() == []
    used = await client.post("/reset-password", data=data)
    assert used.status_code == 410 and "Ask for a new link" in used.text  # used up
    assert (await login(client, "ana@x.com", NEW_PASSWORD)).status_code == 303
    actions = await _actions(session, "password_reset.")
    assert actions == ["password_reset.ignored", "password_reset.requested", "password_reset.done"]


async def test_reset_links_expire_and_only_the_newest_works(client, make_user, session, outbox):
    await make_user("ana@x.com")
    token = await csrf_of(client, "/forgot-password")
    for _ in range(2):
        await client.post("/forgot-password", data={"csrf_token": token, "email": "ana@x.com"})
        await mailer.settle()  # emails go out in parallel background tasks: keep their order
    first, second = (re.search(r"token=([\w-]+)", m.get_body(("plain",)).get_content()).group(1) for m in outbox)
    assert (await client.get(f"/reset-password?token={first}")).status_code == 410
    assert (await client.get(f"/reset-password?token={second}")).status_code == 200
    later = datetime.now(UTC) + timedelta(minutes=31)
    clock.set_clock(lambda: later)
    expired = await client.get(f"/reset-password?token={second}")
    assert expired.status_code == 410 and "Ask for a new link" in expired.text
    assert (await client.get("/reset-password?token=")).status_code == 410


async def test_reset_emails_are_limited_per_address(client, make_user, session, outbox):
    await make_user("ana@x.com")
    token = await csrf_of(client, "/forgot-password")
    for _ in range(5):
        assert (await client.post("/forgot-password", data={"csrf_token": token, "email": "ana@x.com"})).status_code == 200
    await mailer.settle()
    assert len(outbox) == 3


async def test_reset_keeps_two_step_sign_in(client, make_user, login_as, session, outbox, fixed_step):
    user = await make_user("ana@x.com")
    await _turn_on(await login_as(user), session, user)
    token = await csrf_of(client, "/forgot-password")
    await client.post("/forgot-password", data={"csrf_token": token, "email": "ana@x.com"})
    await mailer.settle()
    secret = re.search(r"token=([\w-]+)", outbox[-1].get_body(("plain",)).get_content()).group(1)
    await client.post("/reset-password", data={"csrf_token": token, "token": secret, "new_password": NEW_PASSWORD,
                                               "confirm_password": NEW_PASSWORD})
    r = await login(client, "ana@x.com", NEW_PASSWORD)
    assert r.headers["location"] == "/login/verify"  # still asks for the code


# ------------------------------------------------------------------------------- usage page


async def test_usage_page_counts_meetings_people_and_recordings(login_as, make_user, make_meeting, session):
    admin = await make_user("boss@x.com", role="admin", name="Boss")
    ana = await make_user("ana@x.com", name="Ana")
    now = datetime.now(UTC)
    held = await make_meeting(admin, [ana], status="ended", start=now - timedelta(days=2))
    held.started_at, held.ended_at = now - timedelta(days=2), now - timedelta(days=2) + timedelta(minutes=90)
    second = await make_meeting(ana, [admin], status="ended", start=now - timedelta(days=9))
    second.started_at, second.ended_at = now - timedelta(days=9), now - timedelta(days=9) + timedelta(minutes=30)
    old = await make_meeting(admin, status="ended", start=now - timedelta(days=60))
    old.started_at, old.ended_at = now - timedelta(days=60), now - timedelta(days=60) + timedelta(hours=1)
    await make_meeting(admin)  # only scheduled: not counted
    start = held.started_at
    session.add_all([
        Attendance(meeting_id=held.id, user_id=admin.id, identity="a1", joined_at=start, last_seen_at=start,
                   left_at=start + timedelta(minutes=90)),
        Attendance(meeting_id=held.id, user_id=ana.id, identity="a2", joined_at=start, last_seen_at=start,
                   left_at=start + timedelta(minutes=60)),
        Attendance(meeting_id=held.id, guest_name="Visitor", identity="g1", joined_at=start, last_seen_at=start,
                   left_at=start + timedelta(minutes=30)),
        Attendance(meeting_id=second.id, user_id=ana.id, identity="a3", joined_at=second.started_at,
                   last_seen_at=second.started_at, left_at=second.started_at + timedelta(minutes=30)),
        Recording(meeting_id=held.id, status="ready", mime_type="video/webm", part_seconds=60, created_by=admin.id,
                  consent_at=start, created_at=start, total_duration_ms=45 * 60_000, transcript_status="ready"),
        Recording(meeting_id=held.id, status="deleted", mime_type="video/webm", part_seconds=60, created_by=admin.id,
                  consent_at=start, created_at=start, total_duration_ms=10 * 60_000),
    ])
    await session.commit()

    member = await login_as(ana)
    assert (await member.get("/admin/usage")).status_code == 403
    boss = await login_as(admin)
    page = await boss.get("/admin/usage")
    assert page.status_code == 200 and 'aria-current="page"><svg class="icon"><use href="#i-poll"/></svg>Usage' in page.text
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", page.text))
    assert "Meetings held 2 2.0 hours in total" in text
    assert "People in meetings 2 of 2 active staff accounts" in text
    assert "Average per meeting 2.0" in text  # 3 in the first, 1 in the second
    assert "Guest visits 1" in text and "Recordings 1 0.8 hours recorded" in text and "Transcripts 1" in text
    assert "Time in meetings 3.5 h" in text
    assert "<svg class=\"usage-chart\"" in page.text and "Week of" in page.text and "style=" not in page.text
    hosts = page.text[page.text.index("Most active hosts"):page.text.index("Most active people")]
    assert hosts.index("Boss") < hosts.index("Ana")

    year = await boss.get("/admin/usage?days=365")
    assert "Meetings held 3" in re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", year.text))
    assert "last 30 days" in (await boss.get("/admin/usage?days=7")).text  # unknown period -> 30

    csv_file = await boss.get("/admin/usage.csv?days=90")
    assert csv_file.status_code == 200 and csv_file.headers["content-type"].startswith("text/csv")
    assert "csoft-meetings-usage-90-days.csv" in csv_file.headers["content-disposition"]
    assert "Meetings held,3" in csv_file.text and "Week starting,Meetings,Hours" in csv_file.text
    assert await _actions(session, "admin.usage") == ["admin.usage_export"]


async def test_usage_page_with_no_meetings(login_as, make_user):
    boss = await login_as(await make_user("boss@x.com", role="admin"))
    page = await boss.get("/admin/usage")
    assert page.status_code == 200 and "No meetings were started in this period yet." in page.text


async def test_system_status_page_title_is_plain_text(login_as, make_user):
    boss = await login_as(await make_user("boss@x.com", role="admin"))
    page = await boss.get("/admin/system")
    assert "<title>System status · CSoft Meetings</title>" in page.text
    assert page.text.count("Email notifications</h2>") == 1


def test_clearing_a_host_cookie_keeps_the_secure_flag(monkeypatch):
    from starlette.responses import Response

    from app.security import sessions

    monkeypatch.setattr(type(get_settings()), "cookie_secure", property(lambda _self: True))
    response = Response()
    sessions.clear_cookie(response, "__Host-session")
    header = response.headers["set-cookie"]
    assert header.startswith("__Host-session=") and "Max-Age=0" in header
    assert "Secure" in header and "Path=/" in header and "HttpOnly" in header
