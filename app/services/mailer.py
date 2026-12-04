"""Email copies of in-app notifications.

Emails are optional: with no email settings nothing is queued and the app behaves exactly as
before. When they are on, a notification added during a request is queued on the database
session and only sent after that session commits (a rolled-back change never emails anyone).
Sending happens in a background task, so a slow or broken mail server never delays a page.
"""
from __future__ import annotations

import asyncio
import base64
import html
import logging
import smtplib
import ssl
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid, parseaddr

import httpx
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.models import User

log = logging.getLogger(__name__)

PENDING_KEY = "pending_emails"
SUBJECT_MAX = 150
SMTP_TIMEOUT = 20
_LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")
BREVO_URL = "https://api.brevo.com/v3/smtp/email"

# Running send tasks, kept so they are not garbage-collected mid-way (and so tests can wait).
_tasks: set[asyncio.Task[None]] = set()


@dataclass(frozen=True)
class Outgoing:
    user_ids: tuple[uuid.UUID, ...]
    subject: str
    text: str
    link: str  # path inside the app, e.g. /meetings/<id>
    calendar: str | None = None  # an .ics file to attach (invitations)
    # Account emails (password reset) go out even when someone turned notifications off.
    required: bool = False
    button: str = "Open in CSoft Meetings"


class EmailError(Exception):
    """Sending failed; the message says why in words an admin can act on (never a secret)."""


def enabled() -> bool:
    return get_settings().email_configured


def queue(db: AsyncSession, user_ids: Iterable[uuid.UUID], subject: str, text: str, link: str,
          calendar: str | None = None, *, required: bool = False, button: str = "Open in CSoft Meetings") -> None:
    """Remembers an email for these people; it is sent once `db` commits."""
    ids = tuple(dict.fromkeys(user_ids))
    if not ids or not enabled():
        return
    db.info.setdefault(PENDING_KEY, []).append(Outgoing(ids, subject, text, link, calendar, required, button))


@event.listens_for(Session, "after_commit")
def _after_commit(session: Session) -> None:
    items = session.info.pop(PENDING_KEY, None)
    if not items:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:  # a commit outside the event loop (scripts): nothing to send from
        return
    task = loop.create_task(deliver(items))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


@event.listens_for(Session, "after_soft_rollback")
def _after_rollback(session: Session, _previous_transaction: object) -> None:
    # Every rollback() call, even with no transaction open: what was queued is never sent.
    session.info.pop(PENDING_KEY, None)


def _one_line(value: str, limit: int) -> str:
    return " ".join(value.split())[:limit]


def build_message(settings: Settings, email: str, name: str, item: Outgoing) -> EmailMessage:
    base = settings.app_base_url.rstrip("/")
    url = base + item.link
    account = base + "/account"
    msg = EmailMessage()
    msg["Subject"] = _one_line(item.subject, SUBJECT_MAX)
    msg["From"] = settings.email_from
    msg["To"] = formataddr((_one_line(name, 100), email))
    msg["Date"] = formatdate(usegmt=True)
    msg["Message-ID"] = make_msgid(domain=(settings.email_from.rpartition("@")[2].strip("> ") or None))
    msg["Auto-Submitted"] = "auto-generated"  # out-of-office replies should not answer it
    e = html.escape
    if item.required:
        why_text = "This is an account email; it is sent even when notifications are off.\n"
        why_html = "This is an account email; it is sent even when notifications are off."
    else:
        why_text = ("You get this email because email notifications are on for your account.\n"
                    f"Turn them off on your account page: {account}\n")
        why_html = ("You get this email because email notifications are on for your account. "
                    f'<a href="{e(account)}">Turn them off</a>.')
    msg.set_content(f"Hello {name},\n\n{item.text}\n\n{item.button}: {url}\n\n{why_text}")
    paragraphs = "".join(f"<p>{e(p)}</p>" for p in item.text.split("\n\n") if p.strip())
    msg.add_alternative(
        f"""<!doctype html><html><body style="font-family:Segoe UI,Arial,sans-serif;color:#1f2933;">
<p>Hello {e(name)},</p>
{paragraphs}
<p><a href="{e(url)}" style="background:#1d4ed8;color:#ffffff;padding:8px 14px;border-radius:6px;
text-decoration:none;display:inline-block;">{e(item.button)}</a></p>
<p style="color:#52606d;font-size:13px;">{why_html}</p>
</body></html>""",
        subtype="html",
    )
    if item.calendar:
        msg.add_attachment(item.calendar, subtype="calendar", filename="meeting.ics")
    return msg


def send(settings: Settings, messages: list[EmailMessage]) -> None:
    if settings.brevo_api_key:
        _send_brevo(settings, messages)
    else:
        _send_smtp(settings, messages)


def brevo_payload(message: EmailMessage) -> dict[str, object]:
    """The same email as Brevo's JSON format (both text and HTML parts, attachments in base64)."""
    def person(header: str) -> dict[str, str]:
        name, address = parseaddr(str(message[header] or ""))
        return {"email": address, "name": name} if name else {"email": address}

    payload: dict[str, object] = {"sender": person("From"), "to": [person("To")], "subject": str(message["Subject"]),
                                  "headers": {"Auto-Submitted": "auto-generated"}}
    plain, rich = message.get_body(("plain",)), message.get_body(("html",))
    if plain is not None:
        payload["textContent"] = plain.get_content()
    if rich is not None:
        payload["htmlContent"] = rich.get_content()
    files = []
    for part in message.iter_attachments():
        data = part.get_payload(decode=True)
        raw = data if isinstance(data, bytes) else b""
        files.append({"name": part.get_filename() or "file", "content": base64.b64encode(raw).decode()})
    if files:
        payload["attachment"] = files
    return payload


def _send_brevo(settings: Settings, messages: list[EmailMessage]) -> None:
    """Brevo's HTTPS API: no SMTP port needed (Render's free plan blocks those)."""
    try:
        with httpx.Client(timeout=SMTP_TIMEOUT) as client:
            for message in messages:
                resp = client.post(BREVO_URL, json=brevo_payload(message),
                                   headers={"api-key": settings.brevo_api_key, "accept": "application/json"})
                if resp.status_code == 401:
                    raise EmailError("Brevo refused the API key (check BREVO_API_KEY).")
                if resp.status_code >= 400:
                    raise EmailError(f"Brevo refused the email (HTTP {resp.status_code}). Check that EMAIL_FROM "
                                     "is a verified sender in Brevo.")
    except httpx.HTTPError as exc:
        raise EmailError("Could not reach Brevo (network problem).") from exc


def _send_smtp(settings: Settings, messages: list[EmailMessage]) -> None:
    """Sends over one SMTP connection, always encrypted except to a mail server on this machine."""
    context = ssl.create_default_context()
    try:
        if settings.smtp_port == 465:
            smtp: smtplib.SMTP = smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, timeout=SMTP_TIMEOUT,
                                                 context=context)
        else:
            smtp = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=SMTP_TIMEOUT)
        with smtp:
            if settings.smtp_port != 465 and settings.smtp_host not in _LOCAL_HOSTS:
                smtp.starttls(context=context)
            if settings.smtp_user:
                smtp.login(settings.smtp_user, settings.smtp_password)
            for message in messages:
                smtp.send_message(message)
    except smtplib.SMTPAuthenticationError as exc:
        raise EmailError("The mail server refused the SMTP user name or password.") from exc
    except (smtplib.SMTPException, ssl.SSLError) as exc:
        raise EmailError(f"The mail server refused the email ({type(exc).__name__}).") from exc
    except OSError as exc:
        raise EmailError("Could not connect to the mail server (check SMTP_HOST and SMTP_PORT).") from exc


async def deliver(items: list[Outgoing]) -> None:
    """Looks up who still wants emails, then sends. Never raises: failures are only logged."""
    from app.db import get_sessionmaker  # here: app.db imports the models at start-up

    settings = get_settings()
    try:
        ids = {uid for item in items for uid in item.user_ids}
        async with get_sessionmaker()() as db:
            rows = (
                await db.execute(
                    select(User.id, User.email, User.display_name, User.email_notifications).where(
                        User.id.in_(ids), User.is_active.is_(True)
                    )
                )
            ).all()
        people = {row.id: row for row in rows}
        messages = [
            build_message(settings, people[uid].email, people[uid].display_name, item)
            for item in items
            for uid in item.user_ids
            if uid in people and (item.required or people[uid].email_notifications)
        ]
        if messages:
            await asyncio.to_thread(send, settings, messages)
            log.info("emails sent", extra={"count": len(messages)})
    except EmailError as exc:
        log.warning("emails not sent: %s", exc)
    except Exception:
        log.exception("emails not sent")


async def send_test(email: str, name: str) -> None:
    """For the admin's "Send a test email" button. Raises EmailError with a readable reason."""
    settings = get_settings()
    if not settings.email_configured:
        raise EmailError("Email is not set up: add EMAIL_FROM and BREVO_API_KEY (or SMTP_HOST) to the server settings.")
    item = Outgoing((), "Test email from CSoft Meetings",
                    "This is a test. Email notifications from the meeting platform are working.", "/")
    await asyncio.to_thread(send, settings, [build_message(settings, email, name, item)])


async def settle() -> None:
    """Waits for running send tasks (tests and shutdown)."""
    if _tasks:
        await asyncio.gather(*list(_tasks), return_exceptions=True)
