"""New meeting features in a real browser with the strict CSP enforced: recurring meetings,
the calendar, notifications, agenda, shared notes, polls, the guest waiting room, the meeting
lock, reactions and keyboard shortcuts. LiveKit points at a closed local port, so the video
never connects - everything here must work without it."""
from __future__ import annotations

import re
from datetime import datetime, timedelta

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import HOST, STAFF, login

pytestmark = pytest.mark.e2e


def _strict_page(new_page, allow_video_errors=False):
    """CSP is enforced; console errors are kept. In the room the only allowed errors are the
    video service being unreachable (there is no LiveKit server in these tests)."""
    page = new_page(bypass_csp=False)
    errors: list[str] = []

    def keep(text):
        if allow_video_errors and not re.search(r"Content Security Policy|Refused to", text):
            return
        errors.append(text)

    page.on("console", lambda m: keep(m.text) if m.type == "error" else None)
    page.on("pageerror", lambda e: keep(str(e)))
    return page, errors


def _new_meeting(page, base, title, repeat="none", count=4, minutes_from_now=1440):
    page.goto(base + "/meetings/new")
    page.fill("#title", title)
    when = datetime.now() + timedelta(minutes=minutes_from_now)
    page.fill("#date", when.strftime("%Y-%m-%d"))
    page.fill("#time", when.strftime("%H:%M"))
    page.fill("#timezone", "Asia/Dhaka")
    page.check("text=Sam Staff")
    page.select_option("#repeat", repeat)
    if repeat != "none":
        page.fill("#repeat_count", str(count))
    page.click("button:has-text('Schedule meeting')")
    page.wait_for_url(re.compile(r".*/meetings/[0-9a-f-]{36}.*"))
    return re.search(r"/meetings/([0-9a-f-]{36})", page.url).group(1)


def test_weekly_series_shows_in_calendar_and_notifies_staff(server, new_page):
    host, errors = _strict_page(new_page)
    login(host, server, HOST)
    mid = _new_meeting(host, server, "Weekly planning", repeat="weekly", count=3)
    assert "Meeting 1 of 3" in host.inner_text("body")

    month = (datetime.now() + timedelta(days=1)).strftime("%Y-%m")
    host.goto(f"{server}/calendar?month={month}")
    assert host.locator(".calendar-grid .cal-item:has-text('Weekly planning')").count() >= 1

    staff, staff_errors = _strict_page(new_page)
    login(staff, server, STAFF)
    badge = staff.locator(".notif-count")
    assert badge.count() == 1 and int(badge.inner_text()) >= 1
    staff.click("a.notif-link")
    assert "invited you to" in staff.inner_text("main") and "3 meetings, every week" in staff.inner_text("main")
    staff.goto(server + "/")
    assert staff.locator(".notif-count").count() == 0

    # Cancel this and the later meetings of the series (asks first).
    host.goto(f"{server}/meetings/{mid}")
    host.on("dialog", lambda d: d.accept())
    host.click("button:has-text('Cancel this and later meetings')")
    host.wait_for_load_state("networkidle")
    assert host.locator(".series-list .pill:has-text('Cancelled')").count() == 3  # from the first: all of them
    assert errors == [] and staff_errors == []


def test_meet_now_opens_the_device_check(server, new_page):
    page, errors = _strict_page(new_page)
    login(page, server, HOST)
    page.click("button:has-text('Meet now')")
    page.wait_for_url(re.compile(r".*/meetings/[0-9a-f-]{36}/lobby"))
    assert "Instant meeting - Hana Host" in page.inner_text("body")
    assert errors == []


def test_agenda_and_shared_notes_with_a_conflict(server, new_page):
    host, errors = _strict_page(new_page)
    login(host, server, HOST)
    mid = _new_meeting(host, server, "Notes review")
    for topic in ("Welcome", "Budget review"):
        host.fill("#agenda-title", topic)
        host.fill("#agenda-min", "15")
        host.click("#agenda button:has-text('Add')")
        host.wait_for_load_state("networkidle")
    assert host.locator(".agenda-list li").count() == 2
    assert "about 30 min" in host.inner_text("#agenda")

    staff, staff_errors = _strict_page(new_page)
    login(staff, server, STAFF)
    staff.goto(f"{server}/meetings/{mid}")
    assert "Budget review" in staff.inner_text("#agenda")
    assert staff.locator("#agenda-title").count() == 0  # invited staff read the agenda, cannot edit it

    # Both open the notes; the host saves first.
    host.fill("#notes-text", "Decision: launch on the 15th")
    expect(host.locator("#notes .notes-status")).to_have_text(re.compile("^Saved"))
    staff.fill("#notes-text", "Sam's idea")
    staff.wait_for_selector("#notes .notes-conflict:not(.d-none)")
    assert "Hana Host saved a newer version" in staff.inner_text("#notes .notes-status")
    staff.click("#notes .notes-load-theirs")
    assert staff.input_value("#notes-text") == "Decision: launch on the 15th"
    staff.fill("#notes-text", "Decision: launch on the 15th\nSam: book the hall")
    expect(staff.locator("#notes .notes-status")).to_have_text(re.compile("^Saved"))
    host.reload()
    assert "Sam: book the hall" in host.input_value("#notes-text")
    # The browser itself logs the expected 409 answer to the stale save; nothing else may appear.
    assert errors == [] and [e for e in staff_errors if "409 (Conflict)" not in e] == []


def test_polls_in_the_room_and_results_on_the_meeting_page(server, new_page):
    host, errors = _strict_page(new_page, allow_video_errors=True)
    login(host, server, HOST)
    mid = _new_meeting(host, server, "Lunch poll", minutes_from_now=5)
    host.goto(f"{server}/meetings/{mid}/room")
    host.click("#btn-polls")
    host.fill("#poll-question", "Lunch?")
    host.fill("#poll-options", "Rice\nNoodles")
    host.click("button:has-text('Start poll')")
    host.wait_for_selector(".room-poll:has-text('Lunch?')")

    staff, staff_errors = _strict_page(new_page, allow_video_errors=True)
    login(staff, server, STAFF)
    staff.goto(f"{server}/meetings/{mid}/room")
    assert staff.locator("#poll-form").count() == 0  # only the host starts polls
    staff.wait_for_selector("#poll-badge:not(.d-none)")  # an open poll they have not answered
    staff.click("#btn-polls")
    staff.wait_for_selector(".room-poll-option")
    assert "vote to see results" in staff.inner_text(".room-poll")
    staff.click(".room-poll-option:has-text('Noodles')")
    staff.wait_for_selector(".room-poll-option.is-mine:has-text('Noodles - 1 (100%)')")

    host.click(".room-poll button:has-text('Close poll')")
    host.wait_for_selector(".room-poll:has-text('Closed')")
    host.goto(f"{server}/meetings/{mid}")
    assert "Lunch?" in host.inner_text("#polls") and "1 vote(s)" in host.inner_text("#polls")
    assert errors == [] and staff_errors == []


def test_guest_waits_until_the_host_lets_them_in_and_lock_keeps_others_out(server, new_page):
    host, errors = _strict_page(new_page, allow_video_errors=True)
    login(host, server, HOST)
    mid = _new_meeting(host, server, "Client demo", minutes_from_now=5)
    host.fill("#label", "Acme")
    host.click("button:has-text('Create link')")
    link = host.input_value("input[aria-label='Guest link']")

    guest, guest_errors = _strict_page(new_page, allow_video_errors=True)
    guest.goto(link + "/room?name=Cara")
    guest.wait_for_selector("#waiting-overlay:not(.d-none)")
    assert "Waiting for the host" in guest.inner_text("#waiting-overlay")

    host.goto(f"{server}/meetings/{mid}/room")
    host.wait_for_selector("#waiting-badge:not(.d-none)")
    host.click("#btn-participants")
    host.wait_for_selector(".room-waiting-row:has-text('Cara')")
    host.click(".room-waiting-row button:has-text('Admit')")
    guest.wait_for_selector("#waiting-overlay.d-none", state="attached")
    host.wait_for_selector("#waiting-list:has-text('Nobody is waiting')")

    # Lock: the header shows it, and a second guest is told the meeting is locked.
    host.click("#btn-lock")
    host.wait_for_selector("#room-locked:not(.d-none)")
    assert host.inner_text("#btn-lock") == "Unlock meeting"
    late, late_errors = _strict_page(new_page, allow_video_errors=True)
    late.goto(link + "/room?name=Dan")
    late.wait_for_selector("#waiting-overlay:not(.d-none)")
    host.wait_for_selector(".room-waiting-row:has-text('Dan')")
    host.click(".room-waiting-row:has-text('Dan') button:has-text('Admit')")
    expect(late.locator("#room-status")).to_contain_text("locked")
    host.click("#btn-lock")
    host.wait_for_selector("#room-locked.d-none", state="attached")
    assert errors == [] and guest_errors == [] and late_errors == []


def test_reactions_panel_and_keyboard_shortcuts(server, new_page):
    page, errors = _strict_page(new_page, allow_video_errors=True)
    login(page, server, HOST)
    mid = _new_meeting(page, server, "Shortcut check", minutes_from_now=5)
    page.goto(f"{server}/meetings/{mid}/room")
    page.keyboard.press("Shift+?")
    page.wait_for_selector("#shortcuts-panel:not(.d-none)")
    assert "Alt + M" in page.inner_text("#shortcuts-panel")
    page.keyboard.press("Escape")
    page.wait_for_selector("#shortcuts-panel.d-none", state="attached")
    page.keyboard.press("Alt+r")
    page.wait_for_selector("#reactions-panel:not(.d-none)")
    labels = page.locator("#reaction-menu button").all_inner_texts()
    assert len(labels) == 8 and all(len(t.split(" ", 1)[1]) > 2 for t in labels)  # every emoji has words
    page.click("#reaction-menu button:has-text('Clap')")
    page.wait_for_selector(".room-reaction:has-text('You: Clap')")
    page.keyboard.press("Alt+c")
    page.wait_for_selector("#chat-panel:not(.d-none)")
    assert page.locator("#reactions-panel.d-none").count() == 1  # one side panel at a time
    page.click("#btn-agenda")
    page.wait_for_selector("#agenda-list:has-text('No agenda')")
    page.click("#btn-notes")
    page.wait_for_selector("#notes-panel:not(.d-none) #notes-text")
    assert errors == []


def test_new_pages_fit_a_phone(server, new_page):
    page = new_page(viewport={"width": 375, "height": 812})
    login(page, server, HOST)
    for path in ("/calendar", "/notifications", "/"):
        page.goto(server + path)
        overflow = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
        assert overflow <= 0, path
