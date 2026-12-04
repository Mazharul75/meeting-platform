"""Recurring meetings, Meet now, the calendar and in-app notifications."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.models import Meeting, Notification


def _local(days=2):
    return (datetime.now(UTC) + timedelta(days=days)).strftime("%Y-%m-%dT10:00")


def _form(c, **over):
    return {"csrf_token": c.csrf, "title": "Standup", "mode": "online", "start": _local(), "duration": "15",
            "timezone": "Asia/Dhaka", **over}


async def test_weekly_series_creates_linked_meetings_and_notifies_once(login_as, make_user, session):
    host, ivy = await make_user("h@x.com", name="Hana"), await make_user("i@x.com", name="Ivy")
    c = await login_as(host)
    r = await c.post("/meetings/new", data=_form(c, repeat="weekly", repeat_count="4", user_ids=[str(ivy.id)]))
    assert r.status_code == 303
    meetings = (await session.execute(select(Meeting).order_by(Meeting.scheduled_start))).scalars().all()
    assert len(meetings) == 4 and len({m.series_id for m in meetings}) == 1 and meetings[0].series_id
    assert [(b.scheduled_start - a.scheduled_start).days for a, b in zip(meetings, meetings[1:], strict=False)] == [7, 7, 7]
    assert all(len(m.members) == 2 for m in meetings)
    notes = (await session.execute(select(Notification))).scalars().all()
    assert len(notes) == 1 and notes[0].user_id == ivy.id and "4 meetings, every week" in notes[0].text

    detail = (await c.get(f"/meetings/{meetings[1].id}")).text
    assert "Recurring series" in detail and "Meeting 2 of 4" in detail


async def test_bad_repeat_values_are_refused(login_as, make_user):
    c = await login_as(await make_user("h@x.com"))
    for over in ({"repeat": "yearly"}, {"repeat": "weekly", "repeat_count": "1"}, {"repeat": "daily", "repeat_count": "40"}):
        assert (await c.post("/meetings/new", data=_form(c, **over))).status_code == 422, over


async def test_cancel_this_and_later_meetings_of_a_series(login_as, make_user, session):
    host, ivy = await make_user("h@x.com"), await make_user("i@x.com")
    c = await login_as(host)
    await c.post("/meetings/new", data=_form(c, repeat="daily", repeat_count="4", user_ids=[str(ivy.id)]))
    meetings = (await session.execute(select(Meeting).order_by(Meeting.scheduled_start))).scalars().all()
    ic = await login_as(ivy)
    assert (await ic.post(f"/meetings/{meetings[1].id}/cancel-series", data={"csrf_token": ic.csrf})).status_code == 403
    r = await c.post(f"/meetings/{meetings[1].id}/cancel-series", data={"csrf_token": c.csrf})
    assert r.status_code == 303
    for m in meetings:
        await session.refresh(m)
    assert [m.status for m in meetings] == ["scheduled", "cancelled", "cancelled", "cancelled"]
    cancelled = (await session.execute(select(Notification).where(Notification.kind == "cancelled"))).scalars().all()
    assert len(cancelled) == 1 and "2 later meeting(s)" in cancelled[0].text


async def test_meet_now_opens_the_device_check_for_a_meeting_starting_now(login_as, make_user, session):
    host = await make_user("h@x.com", name="Hana")
    c = await login_as(host)
    r = await c.post("/meetings/instant", data={"csrf_token": c.csrf})
    meeting = (await session.execute(select(Meeting))).scalar_one()
    assert r.status_code == 303 and r.headers["location"] == f"/meetings/{meeting.id}/lobby"
    assert meeting.title == "Instant meeting - Hana" and meeting.host_id == host.id
    assert abs((meeting.scheduled_start - datetime.now(UTC)).total_seconds()) < 120
    assert (await c.get(r.headers["location"])).status_code == 200


async def test_calendar_shows_only_meetings_this_person_may_see(login_as, make_user, make_meeting):
    host, ivy, other = await make_user("h@x.com"), await make_user("i@x.com"), await make_user("o@x.com")
    start = datetime.now(UTC) + timedelta(days=1)
    await make_meeting(host, [ivy], title="Budget review", start=start)
    await make_meeting(other, title="Secret plan", start=start)
    month = start.strftime("%Y-%m")
    for who, sees in ((host, True), (ivy, True), (other, False)):
        page = (await (await login_as(who)).get(f"/calendar?month={month}")).text
        assert ("Budget review" in page) is sees
    admin = await make_user("a@x.com", "admin")
    page = (await (await login_as(admin)).get(f"/calendar?month={month}")).text
    assert "Budget review" in page and "Secret plan" in page


async def test_calendar_handles_bad_months_and_navigation(login_as, make_user):
    c = await login_as(await make_user("h@x.com"))
    for month in ("", "nonsense", "1800-01", "2026-13"):
        assert (await c.get(f"/calendar?month={month}")).status_code == 200, month
    page = (await c.get("/calendar?month=2026-12")).text
    assert "December 2026" in page and "month=2026-11" in page and "month=2027-01" in page


async def test_bell_counts_unread_notifications_and_the_page_marks_them_read(login_as, make_user, make_meeting):
    host, ivy = await make_user("h@x.com", name="Hana"), await make_user("i@x.com")
    m = await make_meeting(host)
    hc = await login_as(host)
    await hc.post(f"/meetings/{m.id}/invite", data={"csrf_token": hc.csrf, "user_ids": [str(ivy.id)]})
    ic = await login_as(ivy)
    home = (await ic.get("/", headers={"Accept": "text/html"})).text
    assert 'class="notif-count">1<' in home
    page = (await ic.get("/notifications", headers={"Accept": "text/html"})).text
    assert "Hana invited you to" in page and "New" in page
    home = (await ic.get("/", headers={"Accept": "text/html"})).text
    assert "notif-count" not in home  # read now
