"""Transcript and meeting-summary flows in a real browser, with the strict CSP enforced."""
from __future__ import annotations

import pytest

from tests.e2e.conftest import HOST, STAFF, login

pytestmark = pytest.mark.e2e

MEETING_BN = (
    "আজকের মিটিং এর এজেন্ডা হলো নতুন ওয়েবসাইটের লঞ্চ আর ক্লায়েন্টের পেমেন্ট। "
    "আমরা সিদ্ধান্ত নিলাম যে ওয়েবসাইট আগামী মাসের পনেরো তারিখে লঞ্চ হবে। "
    "রাকিব ভাই আপনি বৃহস্পতিবারের মধ্যে মোবাইল ভার্সনের বাগগুলো ফিক্স করে দিবেন। "
    "ঠিক আছে আমি বৃহস্পতিবারের মধ্যে করে দিব। "
    "নাদিয়া আপু এবিসি কোম্পানিকে একটা রিমাইন্ডার ইমেইল পাঠাতে হবে আজকেই।"
)


def _strict_page(new_page):
    """CSP is enforced here (not bypassed), and every console error or CSP violation is kept."""
    page = new_page(bypass_csp=False)
    errors: list[str] = []
    page.on("console", lambda m: errors.append(f"{m.text} [{m.location.get('url')}]") if m.type == "error" else None)
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.context.on(
        "response", lambda r: errors.append(f"HTTP {r.status} {r.request.method} {r.url}") if r.status >= 400 else None
    )
    return page, errors


def test_host_sees_transcript_and_summary_with_owners_and_deadlines(server, new_page, seed_recording):
    rid = seed_recording("Weekly sync BN", MEETING_BN)
    page, errors = _strict_page(new_page)
    login(page, server, HOST)
    page.goto(f"{server}/recordings/{rid}")
    page.wait_for_selector("#insights-body h3")

    headings = page.locator("#insights-body h3").all_inner_texts()
    assert headings[:2] == ["Action items", "Decisions"]  # what hosts act on comes first
    tasks = page.locator("#insights-body ul").first.locator("li").all_inner_texts()
    assert any("Owner: রাকিব ভাই" in t and "Due: বৃহস্পতিবারের মধ্যে" in t for t in tasks)
    assert any("Owner: নাদিয়া আপু" in t and "Due: আজকেই" in t for t in tasks)
    assert not any(t.startswith("ঠিক আছে") for t in tasks)  # the "ok, I will" reply is merged
    assert "Summary ready: 2 action items, 1 decision." in page.inner_text("#insights-status")

    # Long transcripts can be expanded; the label follows.
    page.click("#btn-expand-transcript")
    assert page.inner_text("#btn-expand-transcript") == "Show less"

    # Downloads: readable name and a UTF-8 BOM so Notepad/Office show Bangla correctly.
    with page.expect_download() as dl:
        page.click("#btn-download-transcript")
    assert dl.value.suggested_filename.startswith("Weekly-sync-BN-") and dl.value.suggested_filename.endswith(
        "-transcript.txt"
    )
    data = open(dl.value.path(), "rb").read()
    assert data.startswith(b"\xef\xbb\xbf") and "রাকিব".encode() in data
    with page.expect_download() as dl:
        page.click("#btn-download-summary")
    summary = open(dl.value.path(), "rb").read().decode("utf-8-sig")
    assert summary.startswith("Meeting summary - Weekly sync BN") and "(Owner: রাকিব ভাই" in summary

    # Copy buttons give visible feedback.
    page.context.grant_permissions(["clipboard-read", "clipboard-write"])
    page.click("text=Copy summary")
    page.wait_for_selector("text=Copied")
    assert errors == [], errors  # nothing broke, and nothing was blocked by the CSP


def test_offline_transcription_computer_shows_a_clear_message(server, new_page, seed_recording):
    rid = seed_recording("No worker today")
    page, errors = _strict_page(new_page)
    login(page, server, HOST)
    page.goto(f"{server}/recordings/{rid}")
    page.click("#btn-generate-transcript")
    page.wait_for_selector("#transcript-status.text-danger", timeout=30000)
    assert "offline" in page.inner_text("#transcript-status")
    assert page.inner_text("#btn-generate-transcript").strip() == "Try again"
    assert page.is_enabled("#btn-generate-transcript")
    # The reason is kept: after a reload the page still says why.
    page.reload()
    assert "offline" in page.inner_text("#transcript-status")
    assert errors == [], errors


def test_invited_staff_does_not_see_transcript_tools(server, new_page, seed_recording):
    rid = seed_recording("Staff view", MEETING_BN)
    page, _ = _strict_page(new_page)
    login(page, server, STAFF)
    page.goto(f"{server}/recordings/{rid}")
    page.wait_for_selector("#part-list")
    assert page.locator("#insights-card").count() == 0
    assert page.locator("#btn-generate-transcript").count() == 0
    assert page.request.get(f"{server}/recordings/{rid}/insights").status == 403


def test_recording_page_fits_a_phone(server, new_page, seed_recording):
    rid = seed_recording("Phone check", MEETING_BN * 3)
    page = new_page(viewport={"width": 375, "height": 812})
    login(page, server, HOST)
    page.goto(f"{server}/recordings/{rid}")
    page.wait_for_selector("#insights-body h3")
    overflow = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
    assert overflow <= 1, overflow


def test_transcript_lines_show_times_that_play_the_recording(server, new_page, seed_recording):
    rid = seed_recording("Timed lines", MEETING_BN)
    page, errors = _strict_page(new_page)
    login(page, server, HOST)
    page.goto(f"{server}/recordings/{rid}")
    page.wait_for_selector("#transcript-lines .ts-jump")
    times = page.locator("#transcript-lines .ts-jump").all_inner_texts()
    assert times[:3] == ["0:00", "0:05", "0:10"]
    assert page.locator("#transcript-text").is_hidden()  # the plain copy stays for "Copy transcript"
    page.locator("#transcript-lines .ts-jump").nth(1).click()
    page.wait_for_function("document.getElementById('player-status').textContent.length > 0")
    with page.expect_download() as dl:
        page.click("#btn-download-transcript")
    assert "[0:05] " in open(dl.value.path(), encoding="utf-8-sig").read()
    assert not [e for e in errors if "Content Security Policy" in e or "Uncaught" in e], errors


def test_regenerate_asks_first_and_restarts_the_transcript(server, new_page, seed_recording):
    rid = seed_recording("Regenerate me", MEETING_BN)
    page, errors = _strict_page(new_page)
    login(page, server, HOST)
    page.goto(f"{server}/recordings/{rid}")
    page.wait_for_selector("#insights-body h3")
    page.once("dialog", lambda d: d.dismiss())  # "No": nothing changes
    page.click("#btn-regenerate-transcript")
    assert page.is_visible("#transcript-result")
    page.once("dialog", lambda d: d.accept())
    page.click("#btn-regenerate-transcript")
    # This test server has a worker token but no worker, so the new run ends with "offline".
    page.wait_for_selector("#transcript-status.text-danger", timeout=30000)
    assert "offline" in page.inner_text("#transcript-status")
    assert page.is_hidden("#insights-card")
    assert not [e for e in errors if "Content Security Policy" in e or "Uncaught" in e], errors


def test_search_finds_words_inside_transcripts(server, new_page, seed_recording):
    seed_recording("Payment follow-up", MEETING_BN)
    page, errors = _strict_page(new_page)
    login(page, server, HOST)
    page.goto(f"{server}/recordings")
    page.fill("#recording-search", "রিমাইন্ডার")
    page.wait_for_selector("#transcript-results:not(.d-none) mark")
    hit = page.locator(".transcript-hit").first
    assert "Payment follow-up" in hit.inner_text() and hit.locator("mark").inner_text() == "রিমাইন্ডার"
    hit.locator("a").click()
    page.wait_for_selector("#insights-body h3")
    assert not [e for e in errors if "Content Security Policy" in e or "Uncaught" in e], errors

    staff, _ = _strict_page(new_page)
    login(staff, server, STAFF)
    staff.goto(f"{server}/recordings")
    staff.fill("#recording-search", "রিমাইন্ডার")
    staff.wait_for_timeout(1200)
    assert staff.is_hidden("#transcript-results")  # transcripts are for hosts and admins only


def test_spoken_language_choice_is_sent_and_remembered(server, new_page, seed_recording):
    rid = seed_recording("Language choice")
    page, errors = _strict_page(new_page)
    login(page, server, HOST)
    page.goto(f"{server}/recordings/{rid}")
    assert page.input_value("#transcript-language") == "auto"  # mixed meetings are the default
    page.select_option("#transcript-language", "en")
    page.click("#btn-generate-transcript")
    page.wait_for_selector("#transcript-status.text-danger", timeout=30000)  # no worker in this test
    assert page.request.get(f"{server}/recordings/{rid}/transcript").json()["language"] == "en"
    page.reload()
    assert page.input_value("#transcript-language") == "en"
    assert not [e for e in errors if "Content Security Policy" in e or "Uncaught" in e], errors
