"""My account (details, password, devices) and the printable meeting minutes in a real browser
with the strict CSP enforced."""
from __future__ import annotations

import pytest

from tests.e2e.conftest import ADMIN, HOST, login
from tests.e2e.test_transcript_flows import MEETING_BN, _strict_page
from tests.e2e.test_transcript_tools_flows import _no_errors

pytestmark = pytest.mark.e2e


def test_minutes_page_from_the_summary_card_prints(server, new_page, seed_recording):
    rid = seed_recording("Minutes BN", MEETING_BN)
    page, errors = _strict_page(new_page)
    login(page, server, HOST)
    page.goto(f"{server}/recordings/{rid}")
    page.wait_for_selector("#btn-minutes:visible")
    page.click("#btn-minutes")
    page.wait_for_url(f"{server}/recordings/{rid}/minutes")
    assert page.inner_text("h1") == "Minutes BN"
    assert "Invited: Hana Host, Sam Staff." in page.inner_text("article")
    first = page.locator(".minutes-transcript p").first.inner_text()
    assert first.startswith("0:00") and "Hana Host:" in first
    assert page.locator("text=Action items").count() == 1
    assert page.locator("h2", has_text="Agenda (as said in the meeting)").count() == 1  # none was typed in
    page.evaluate("window.print = () => { window.__printed = true; }")
    page.click("button[data-print]")
    assert page.evaluate("window.__printed") is True
    page.emulate_media(media="print")
    assert not page.locator(".topnav").is_visible() and not page.locator(".minutes-toolbar").is_visible()
    _no_errors(errors)


def test_account_details_password_and_devices(server, new_page):
    admin, errors = _strict_page(new_page)
    login(admin, server, ADMIN)
    admin.goto(f"{server}/admin/users")
    admin.fill("#display_name", "Pia Profile")
    admin.fill("#email", "pia@e2e.test")
    admin.fill("#password", "pia-password-123")
    admin.click("form[action='/admin/users'] button[type=submit]")
    admin.wait_for_selector("text=pia@e2e.test")

    page, more_errors = _strict_page(new_page)
    login(page, server, ("pia@e2e.test", "pia-password-123"))
    page.click("a.me-link")
    page.wait_for_url(f"{server}/account")
    assert page.locator(".pill", has_text="This device").count() == 1
    page.fill("#display_name", "Pia Rahman")
    page.fill("#timezone", "Europe/London")
    page.uncheck("#email_notifications")
    page.click("form[action='/account/profile'] button[type=submit]")
    page.wait_for_selector("text=Your details were saved.")
    assert page.inner_text(".me-name") == "Pia Rahman"
    assert not page.is_checked("#email_notifications")

    page.fill("#current_password", "wrong-password-000")
    page.fill("#new_password", "pia-new-password-456")
    page.fill("#confirm_password", "pia-new-password-456")
    page.click("form[action='/account/password'] button[type=submit]")
    page.wait_for_selector("text=Your current password is not correct.")
    page.fill("#current_password", "pia-password-123")
    page.fill("#new_password", "pia-new-password-456")
    page.fill("#confirm_password", "pia-new-password-456")
    page.click("form[action='/account/password'] button[type=submit]")
    page.wait_for_selector("text=Every other device was signed out.")

    again, last_errors = _strict_page(new_page)
    login(again, server, ("pia@e2e.test", "pia-new-password-456"))
    assert again.inner_text(".me-name") == "Pia Rahman"
    # the 422 of the wrong current password is expected; nothing else may fail
    _no_errors([e for e in errors + more_errors + last_errors if "HTTP 422" not in e])
