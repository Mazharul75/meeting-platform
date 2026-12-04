"""The "My account" page, email notifications (with calendar files) and printable meeting minutes."""
from __future__ import annotations

import smtplib
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.config import get_settings
from app.models import AgendaItem, Attendance, AuditLog, Notification, User
from app.services import mailer
from tests.conftest import PASSWORD, login
from tests.integration.test_recordings import H, _recording_with_two_parts
from tests.integration.test_scheduling_features import _form
from tests.integration.test_transcript_features import _ready, _two_lines_per_part

NEW_PASSWORD = "a brand new passphrase"


async def _actions(session, prefix):
    rows = (await session.execute(select(AuditLog.action).where(AuditLog.action.startswith(prefix)))).scalars()
    return list(rows)


# ---------------------------------------------------------------------------------- account


async def test_account_page_shows_details_and_this_device(login_as, make_user):
    c = await login_as(await make_user("h@x.com", name="Hana"))
    page = await c.get("/account")
    assert page.status_code == 200
    assert 'value="Hana"' in page.text and "h@x.com" in page.text and "This device" in page.text
    assert "Email is not set up on this server yet" in page.text  # no SMTP in tests
    assert 'href="/account"' in (await c.get("/")).text  # reachable from the top bar


async def test_account_needs_a_login(client):
    r = await client.get("/account")
    assert r.status_code in (302, 303) and "/login" in r.headers["location"]


async def test_profile_changes_are_saved_and_checked(login_as, make_user, session):
    user = await make_user("h@x.com", name="Hana")
    c = await login_as(user)
    bad = await c.post("/account/profile", data={"csrf_token": c.csrf, "display_name": "  ", "timezone": "Mars/Base"})
    assert bad.status_code == 422
    assert "Please enter your name." in bad.text and "valid time zone" in bad.text
    ok = await c.post("/account/profile", data={"csrf_token": c.csrf, "display_name": "  Hana   Rahman ",
                                                 "timezone": "Europe/London"})  # switch left off = no emails
    assert ok.status_code == 303 and ok.headers["location"] == "/account?ok=profile"
    await session.refresh(user)
    assert (user.display_name, user.timezone, user.email_notifications) == ("Hana Rahman", "Europe/London", False)
    assert "Your details were saved." in (await c.get("/account?ok=profile")).text
    assert await _actions(session, "account.") == ["account.profile"]
    # no CSRF token: refused
    assert (await c.post("/account/profile", data={"display_name": "X", "timezone": "UTC"})).status_code == 403


async def test_password_change_checks_everything_then_signs_out_other_devices(login_as, make_user, make_client, session):
    user = await make_user("h@x.com")
    c, other_device = await login_as(user), await login_as(user)
    assert "Sign out other devices" in (await c.get("/account")).text

    def form(current=PASSWORD, new=NEW_PASSWORD, confirm=None):
        return {"csrf_token": c.csrf, "current_password": current, "new_password": new,
                "confirm_password": new if confirm is None else confirm}

    cases = [
        (form(current="wrong password!!"), "current password is not correct"),
        (form(new="short"), "at least 12 characters"),
        (form(confirm="something else entirely"), "not the same"),
        (form(new=PASSWORD), "different from the current one"),
    ]
    for data, message in cases:
        r = await c.post("/account/password", data=data)
        assert r.status_code == 422 and message in r.text, message
    assert await _actions(session, "account.") == ["account.password_failed"]

    r = await c.post("/account/password", data=form())
    assert r.status_code == 303
    assert "Every other device was signed out." in (await c.get("/account?ok=changed")).text  # still signed in here
    assert (await other_device.get("/account")).status_code in (302, 303)  # the other one is signed out
    async with make_client() as fresh:
        assert (await login(fresh, user.email, PASSWORD)).status_code == 401
        assert (await login(fresh, user.email, NEW_PASSWORD)).status_code == 303
    assert "account.password" in await _actions(session, "account.")


async def test_sign_out_other_devices_keeps_this_one(login_as, make_user, session):
    user = await make_user("h@x.com")
    c, phone = await login_as(user), await login_as(user)
    r = await c.post("/account/sign-out-others", data={"csrf_token": c.csrf})
    assert r.status_code == 303
    assert (await c.get("/account")).status_code == 200
    assert (await phone.get("/account")).status_code in (302, 303)
    entry = (await session.execute(select(AuditLog).where(AuditLog.action == "account.sign_out_others"))).scalar_one()
    assert entry.details == {"devices": 1}


def test_device_names_are_short_and_readable():
    from app.routers.account import device_name

    edge = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36 Edg/131.0"
    android = "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 Chrome/131.0 Mobile Safari/537.36"
    iphone = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 Version/18.0 Safari/604.1"
    assert device_name(edge) == "Edge on Windows"
    assert device_name(android) == "Chrome on Android"
    assert device_name(iphone) == "Safari on iPhone"
    assert device_name(None) == "Browser" and device_name("curl/8.0") == "Browser"


# ---------------------------------------------------------------------------------- email


@pytest.fixture
def outbox(monkeypatch):
    """Email turned on, with the SMTP step replaced by a list."""
    settings = get_settings()
    monkeypatch.setattr(settings, "smtp_host", "smtp.example.com")
    monkeypatch.setattr(settings, "email_from", "CSoft Meetings <meetings@example.com>")
    sent: list = []
    monkeypatch.setattr(mailer, "send", lambda _settings, messages: sent.extend(messages))
    return sent


async def test_invitation_emails_carry_a_calendar_file_and_respect_the_switch(login_as, make_user, session, outbox):
    host = await make_user("h@x.com", name="Hana")
    ivy, quiet = await make_user("ivy@x.com", name="Ivy"), await make_user("q@x.com", name="Quiet")
    quiet.email_notifications = False
    await session.commit()
    c = await login_as(host)
    r = await c.post("/meetings/new", data=_form(c, title="Budget review", repeat="weekly", repeat_count="3",
                                                 user_ids=[str(ivy.id), str(quiet.id)]))
    assert r.status_code == 303
    await mailer.settle()
    assert len(outbox) == 1  # Quiet turned emails off; the bell still has it
    assert len((await session.execute(select(Notification))).scalars().all()) == 2
    msg = outbox[0]
    assert msg["To"] == "Ivy <ivy@x.com>" and msg["Auto-Submitted"] == "auto-generated"
    assert 'Hana invited you to "Budget review"' in msg["Subject"] and "3 meetings" in msg["Subject"]
    plain = msg.get_body(("plain",)).get_content()
    assert "http://testserver/meetings/" in plain and "http://testserver/account" in plain
    calendar = [p for p in msg.iter_attachments() if p.get_content_type() == "text/calendar"]
    assert len(calendar) == 1 and calendar[0].get_filename() == "meeting.ics"
    assert calendar[0].get_content().count("BEGIN:VEVENT") == 3  # the whole series


async def test_cancellation_email_marks_the_event_cancelled(login_as, make_user, make_meeting, outbox):
    host, ivy = await make_user("h@x.com"), await make_user("ivy@x.com")
    m = await make_meeting(host, [ivy])
    c = await login_as(host)
    assert (await c.post(f"/meetings/{m.id}/cancel", data={"csrf_token": c.csrf})).status_code == 303
    await mailer.settle()
    assert len(outbox) == 1 and "cancelled" in outbox[0]["Subject"]
    ics = next(outbox[0].iter_attachments()).get_content()
    assert "STATUS:CANCELLED" in ics and f"UID:{m.id}@meeting-platform" in ics


async def test_no_email_without_smtp_settings_or_after_a_rollback(session, make_user):
    user = await make_user("h@x.com")
    mailer.queue(session, [user.id], "s", "t", "/")
    assert mailer.PENDING_KEY not in session.info  # email off: nothing queued

    settings = get_settings()
    settings.smtp_host, settings.email_from = "smtp.example.com", "a@example.com"
    try:
        await session.execute(select(User))  # a request always has its transaction open by now
        mailer.queue(session, [user.id], "s", "t", "/")
        assert len(session.info[mailer.PENDING_KEY]) == 1
        await session.rollback()
        assert mailer.PENDING_KEY not in session.info  # rolled back: never sent
    finally:
        settings.smtp_host, settings.email_from = "", ""


def test_email_headers_cannot_be_injected_and_html_is_escaped():
    settings = get_settings().model_copy(update={"email_from": "M <m@example.com>", "app_base_url": "https://app.test/"})
    item = mailer.Outgoing((), 'Hi\r\nBcc: evil@x.com <b>"x"</b>', "<script>alert(1)</script>", "/meetings/1")
    msg = mailer.build_message(settings, "u@example.com", "Ana\nBcc: x@y.z", item)
    assert "\n" not in msg["Subject"] and msg["Bcc"] is None
    assert msg["To"] == '"Ana Bcc: x@y.z" <u@example.com>'  # one quoted name, still one address
    html = msg.get_body(("html",)).get_content()
    assert "<script>" not in html and "&lt;script&gt;" in html and "https://app.test/meetings/1" in html


class FakeSMTP:
    instances: list[FakeSMTP] = []
    fail: Exception | None = None

    def __init__(self, host, port, timeout=None, context=None):
        self.host, self.port, self.calls = host, port, []
        FakeSMTP.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self, context=None):
        self.calls.append("starttls")

    def login(self, user, password):
        self.calls.append(("login", user))
        if FakeSMTP.fail:
            raise FakeSMTP.fail

    def send_message(self, message):
        self.calls.append(("send", message["To"]))


@pytest.fixture
def fake_smtp(monkeypatch):
    FakeSMTP.instances, FakeSMTP.fail = [], None
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSMTP)
    return FakeSMTP


def _settings(**over):
    base = {"smtp_host": "smtp.gmail.com", "smtp_port": 587, "smtp_user": "me@gmail.com", "smtp_password": "app-pw",
            "email_from": "Meetings <me@gmail.com>"}
    return get_settings().model_copy(update={**base, **over})


def test_smtp_is_always_encrypted_and_logs_in(fake_smtp):
    s = _settings()
    msg = mailer.build_message(s, "a@x.com", "A", mailer.Outgoing((), "Subj", "Text", "/"))
    mailer.send(s, [msg, msg])
    assert fake_smtp.instances[0].calls == ["starttls", ("login", "me@gmail.com"), ("send", "A <a@x.com>"),
                                            ("send", "A <a@x.com>")]
    mailer.send(_settings(smtp_port=465), [msg])  # TLS from the start: no STARTTLS step
    assert fake_smtp.instances[1].calls[0] == ("login", "me@gmail.com")
    mailer.send(_settings(smtp_host="localhost", smtp_port=25, smtp_user=""), [msg])  # a relay on this machine
    assert fake_smtp.instances[2].calls == [("send", "A <a@x.com>")]


@pytest.mark.parametrize(
    ("error", "reason"),
    [(smtplib.SMTPAuthenticationError(535, b"bad"), "user name or password"),
     (smtplib.SMTPServerDisconnected("gone"), "SMTPServerDisconnected"),
     (ConnectionRefusedError(), "Could not connect")],
)
def test_smtp_failures_become_readable_reasons_without_secrets(fake_smtp, error, reason):
    fake_smtp.fail = error
    with pytest.raises(mailer.EmailError) as caught:
        mailer.send(_settings(), [])
    assert reason in str(caught.value) and "app-pw" not in str(caught.value)


async def test_admin_can_send_a_test_email(login_as, make_user, monkeypatch, session):
    admin, member = await make_user("a@x.com", "admin", name="Ada"), await make_user("m@x.com")
    ac, mc = await login_as(admin), await login_as(member)
    page = await ac.get("/admin/system")
    assert "Email notifications" in page.text and "BREVO_API_KEY" in page.text
    r = await ac.post("/admin/system/test-email", data={"csrf_token": ac.csrf})
    assert r.status_code == 200 and "Email is not set up" in r.text
    assert (await mc.post("/admin/system/test-email", data={"csrf_token": mc.csrf})).status_code == 403

    settings = get_settings()
    monkeypatch.setattr(settings, "smtp_host", "smtp.example.com")
    monkeypatch.setattr(settings, "email_from", "M <m@example.com>")
    sent = []
    monkeypatch.setattr(mailer, "send", lambda _s, messages: sent.extend(messages))
    r = await ac.post("/admin/system/test-email", data={"csrf_token": ac.csrf})
    assert "A test email was sent to a@x.com" in r.text and sent[0]["To"] == "Ada <a@x.com>"
    assert await _actions(session, "admin.test_email") == ["admin.test_email", "admin.test_email"]


async def test_failed_sending_is_logged_not_raised(make_user, monkeypatch, caplog):
    user = await make_user("h@x.com")
    settings = get_settings()
    monkeypatch.setattr(settings, "smtp_host", "smtp.example.com")
    monkeypatch.setattr(settings, "email_from", "M <m@example.com>")

    def broken(_s, _m):
        raise mailer.EmailError("Could not connect to the mail server (check SMTP_HOST and SMTP_PORT).")

    monkeypatch.setattr(mailer, "send", broken)
    await mailer.deliver([mailer.Outgoing((user.id,), "s", "t", "/")])
    assert "emails not sent" in caplog.text and "h@x.com" not in caplog.text


# ---------------------------------------------------------------------------------- minutes


async def test_minutes_put_attendance_agenda_summary_and_transcript_on_one_page(
    login_as, make_user, make_meeting, session, storage, monkeypatch
):
    _two_lines_per_part(monkeypatch, texts=("We decided to launch on Monday.", "Rahim will send the report by Friday."))
    rid, hc, ic, oc, ac = await _recording_with_two_parts(login_as, make_user, make_meeting, session, storage)
    before = await hc.get(f"/recordings/{rid}/minutes")
    assert before.status_code == 200 and "There is no transcript yet" in before.text
    assert "Invited: H, I." in before.text  # no one joined the room in this test

    await hc.post(f"/api/recordings/{rid}/speakers", headers=H(hc),
                  json={"turns": [{"name": "Karim", "start": 0, "end": 1.2}]})
    await _ready(hc, rid)
    from app.models import Recording

    recording = await session.get(Recording, uuid.UUID(rid))
    host = (await session.execute(select(User).where(User.email == "h@x.com"))).scalar_one()
    now = datetime.now(UTC)
    session.add_all([
        Attendance(meeting_id=recording.meeting_id, user_id=host.id, identity="u1", joined_at=now - timedelta(minutes=30),
                   last_seen_at=now),
        Attendance(meeting_id=recording.meeting_id, guest_name="Visitor", identity="g1",
                   joined_at=now - timedelta(minutes=10), last_seen_at=now),
        AgendaItem(meeting_id=recording.meeting_id, position=1, title="Launch plan", minutes=10, done=True),
    ])
    await session.commit()

    page = await hc.get(f"/recordings/{rid}/minutes")
    text = page.text
    assert page.status_code == 200 and "Meeting minutes" in text
    assert "Visitor" in text and "Guest" in text and "30 min" in text
    assert "Launch plan" in text and "10 min, done" in text
    assert "Decisions" in text and "We decided to launch on Monday." in text
    assert "Action items" in text and "Rahim" in text and "by Friday" in text
    assert '<span class="minutes-time">0:00</span><strong>Karim:</strong>' in text
    assert '<span class="minutes-time">0:03</span>' in text  # part 2 starts after part 1's 3 s
    assert "js/print.js" in text and "data-print" in text and "onclick" not in text
    assert f'href="/recordings/{rid}/minutes"' in (await hc.get(f"/recordings/{rid}")).text

    # same access as the transcript: invited staff 403, strangers 404, admin allowed
    assert (await ic.get(f"/recordings/{rid}/minutes")).status_code == 403
    assert (await oc.get(f"/recordings/{rid}/minutes")).status_code == 404
    assert (await ac.get(f"/recordings/{rid}/minutes")).status_code == 200
    assert "recording.minutes" in await _actions(session, "recording.minutes")


def test_clock_filter_matches_the_player():
    from app.templating import fmt_clock

    assert [fmt_clock(v) for v in (None, 0, 65.9, 3725, -4)] == ["0:00", "0:00", "1:05", "1:02:05", "0:00"]


async def test_finished_transcript_is_emailed_to_whoever_asked_for_it(
    login_as, make_user, make_meeting, session, storage, monkeypatch, outbox
):
    _two_lines_per_part(monkeypatch)
    rid, hc, ic, oc, ac = await _recording_with_two_parts(login_as, make_user, make_meeting, session, storage)
    await _ready(hc, rid)
    await mailer.settle()
    assert len(outbox) == 1 and outbox[0]["To"].endswith("<h@x.com>")
    assert "is ready" in outbox[0]["Subject"] and f"/recordings/{rid}" in outbox[0].get_body(("plain",)).get_content()
    assert not list(outbox[0].iter_attachments())  # a calendar file only comes with invitations


def _brevo_client(monkeypatch, status=201):
    import httpx

    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(status, json={"messageId": "x"})

    real = httpx.Client
    monkeypatch.setattr(mailer.httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    return requests


def test_brevo_api_sends_text_html_and_the_calendar_file(monkeypatch):
    import base64
    import json

    requests = _brevo_client(monkeypatch)
    s = _settings(brevo_api_key="xkeysib-test", smtp_host="")
    item = mailer.Outgoing((), 'Hana invited you to "Sync"', "Hana invited you.", "/meetings/1",
                           calendar="BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n")
    mailer.send(s, [mailer.build_message(s, "ivy@x.com", "Ivy", item)])
    assert len(requests) == 1
    req = requests[0]
    assert str(req.url) == mailer.BREVO_URL and req.headers["api-key"] == "xkeysib-test"
    body = json.loads(req.content)
    assert body["sender"] == {"email": "me@gmail.com", "name": "Meetings"}
    assert body["to"] == [{"email": "ivy@x.com", "name": "Ivy"}] and body["subject"] == 'Hana invited you to "Sync"'
    assert "Hana invited you." in body["textContent"] and "Open in CSoft Meetings" in body["htmlContent"]
    assert body["attachment"][0]["name"] == "meeting.ics"
    assert base64.b64decode(body["attachment"][0]["content"]).startswith(b"BEGIN:VCALENDAR")


@pytest.mark.parametrize(("status", "reason"), [(401, "API key"), (400, "verified sender")])
def test_brevo_refusals_are_explained(monkeypatch, status, reason):
    _brevo_client(monkeypatch, status)
    s = _settings(brevo_api_key="xkeysib-test")
    msg = mailer.build_message(s, "a@x.com", "A", mailer.Outgoing((), "S", "T", "/"))
    with pytest.raises(mailer.EmailError) as caught:
        mailer.send(s, [msg])
    assert reason in str(caught.value) and "xkeysib" not in str(caught.value)


def test_email_is_on_with_a_sender_and_either_brevo_or_smtp():
    base = get_settings().model_copy(update={"email_from": "", "brevo_api_key": "", "smtp_host": ""})
    assert not base.email_configured
    assert not base.model_copy(update={"brevo_api_key": "k"}).email_configured  # no sender
    brevo = base.model_copy(update={"brevo_api_key": "k", "email_from": "a@x.com"})
    assert brevo.email_configured and brevo.email_method == "Brevo web API"
    smtp = base.model_copy(update={"smtp_host": "mail.x.com", "email_from": "a@x.com"})
    assert smtp.email_configured and smtp.email_method == "SMTP mail.x.com:587"
