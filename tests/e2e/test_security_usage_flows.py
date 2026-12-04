"""Two-step sign-in, the forgot-password page and the admin usage page in a real browser with the
strict CSP enforced."""
from __future__ import annotations

import pytest

from app.security import totp
from tests.e2e.conftest import ADMIN, login
from tests.e2e.test_transcript_flows import _strict_page
from tests.e2e.test_transcript_tools_flows import _no_errors

pytestmark = pytest.mark.e2e


def _add_staff(new_page, server, name, email, password):
    admin, errors = _strict_page(new_page)
    login(admin, server, ADMIN)
    admin.goto(f"{server}/admin/users")
    admin.fill("#display_name", name)
    admin.fill("#email", email)
    admin.fill("#password", password)
    admin.click("form[action='/admin/users'] button[type=submit]")
    admin.wait_for_selector(f"text={email}")
    _no_errors(errors)
    return admin


def test_two_step_sign_in_set_up_and_used(server, new_page):
    admin = _add_staff(new_page, server, "Tara Twostep", "tara@e2e.test", "tara-password-123")
    page, errors = _strict_page(new_page)
    login(page, server, ("tara@e2e.test", "tara-password-123"))
    page.goto(f"{server}/account")
    page.fill("#start_password", "tara-password-123")
    page.click("form[action='/account/two-step/start'] button[type=submit]")
    page.wait_for_selector(".qr-box svg")
    assert page.locator(".qr-box svg title").text_content() == "QR code for your authenticator app"
    # square, unfilled modules: rounded line ends made the code hard for phones to scan
    style = page.eval_on_selector(".qr-box path", "e => [getComputedStyle(e).strokeLinecap, getComputedStyle(e).fill]")
    assert style == ["butt", "none"]
    secret = page.inner_text(".secret-key").replace(" ", "")
    page.fill("#totp_code", totp.code_at(secret, totp.current_step()))
    page.click("form[action='/account/two-step/confirm'] button[type=submit]")
    page.wait_for_selector("text=Save these recovery codes now.")
    codes = page.locator(".recovery-list li").all_inner_texts()
    assert len(codes) == 10
    page.evaluate("window.print = () => { window.__printed = true; }")
    page.click("button[data-print]")
    assert page.evaluate("window.__printed") is True
    assert page.locator(".pill", has_text="On").count() == 1

    phone, more_errors = _strict_page(new_page)
    phone.goto(f"{server}/login")
    phone.fill("#email", "tara@e2e.test")
    phone.fill("#password", "tara-password-123")
    phone.click("button[type=submit]")
    phone.wait_for_url(f"{server}/login/verify")
    phone.fill("#code", "000000")
    phone.click("button[type=submit]")
    phone.wait_for_selector("text=That code is not right.")
    phone.fill("#code", totp.code_at(secret, totp.current_step() + 1))  # the next code: the current one was used
    phone.click("button[type=submit]")
    phone.wait_for_url(f"{server}/")

    admin.goto(f"{server}/admin/users")
    row = admin.locator("tr", has_text="tara@e2e.test")
    assert row.locator(".pill", has_text="Two-step on").count() == 1
    admin.once("dialog", lambda d: d.accept())
    row.locator("button", has_text="Turn off two-step").click()
    admin.wait_for_selector("text=Two-step sign-in was turned off for that account")
    _no_errors(errors + more_errors)


def test_forgot_password_page_without_email(server, new_page):
    page, errors = _strict_page(new_page)
    page.goto(f"{server}/login")
    page.click("text=Forgot your password?")
    page.wait_for_url(f"{server}/forgot-password")
    assert "ask an administrator" in page.inner_text(".auth-card")  # the e2e server has no email settings
    page.click("text=Back to sign in")
    page.wait_for_url(f"{server}/login")
    page.goto(f"{server}/reset-password?token=not-a-real-token")
    assert "This link does not work any more." in page.inner_text(".auth-card")
    _no_errors([e for e in errors if "HTTP 410" not in e])


def test_admin_usage_page(server, new_page):
    page, errors = _strict_page(new_page)
    login(page, server, ADMIN)
    page.goto(f"{server}/admin/system")
    assert page.title() == "System status · CSoft Meetings"
    page.click(".admin-tabs >> text=Usage")
    page.wait_for_url(f"{server}/admin/usage")
    assert page.locator(".stat-card").count() == 8
    page.click("text=90 days")
    page.wait_for_url(f"{server}/admin/usage?days=90")
    assert "last 90 days" in page.inner_text(".page-head")
    with page.expect_download() as info:
        page.click("text=Download CSV")
    assert info.value.suggested_filename == "csoft-meetings-usage-90-days.csv"
    _no_errors(errors)
