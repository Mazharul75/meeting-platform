"""Speaker names, editing, subtitles, Banglish view, search and the admin tools in a real
browser with the strict CSP enforced."""
from __future__ import annotations

import pytest

from tests.e2e.conftest import ADMIN, HOST, login
from tests.e2e.test_transcript_flows import MEETING_BN, _strict_page

pytestmark = pytest.mark.e2e


def _no_errors(errors):
    bad = [e for e in errors if "Content Security Policy" in e or "Uncaught" in e or "HTTP 5" in e]
    assert not bad, bad


def test_lines_show_speakers_unsure_marks_and_talk_time(server, new_page, seed_recording):
    rid = seed_recording("Speakers shown", MEETING_BN)
    page, errors = _strict_page(new_page)
    login(page, server, HOST)
    page.goto(f"{server}/recordings/{rid}")
    page.wait_for_selector("#transcript-lines .ts-speaker")
    speakers = page.locator("#transcript-lines .ts-speaker").all_inner_texts()
    assert speakers[:3] == ["Hana Host:", "Sam Staff:", "Hana Host:"]
    assert page.locator("#transcript-lines .ts-unsure").count() == 1
    assert page.locator("#unsure-note").is_visible()
    assert page.locator("#talk-time .talk-row").count() == 2
    assert "Hana Host" in page.locator("#talk-time").inner_text()
    _no_errors(errors)


def test_banglish_toggle_and_search(server, new_page, seed_recording):
    rid = seed_recording("Banglish view", MEETING_BN)
    page, errors = _strict_page(new_page)
    login(page, server, HOST)
    page.goto(f"{server}/recordings/{rid}")
    page.wait_for_selector("#transcript-lines .ts-line")
    page.click("#btn-script")
    first = page.locator("#transcript-lines .ts-line").first.inner_text()
    assert "ajker" in first and "আজকের" not in first
    assert page.get_attribute("#btn-script", "aria-pressed") == "true"
    page.fill("#transcript-find", "bistar")  # nothing like that was said
    assert page.locator("#transcript-lines .ts-line:visible").count() == 0
    page.fill("#transcript-find", "লঞ্চ")
    assert page.locator("#transcript-lines .ts-line:visible").count() == 2
    assert "2 of 5 lines" in page.inner_text("#transcript-find-count")
    page.click("#btn-script")
    assert "আজকের" in page.locator("#transcript-lines .ts-line").first.inner_text()
    _no_errors(errors)


def test_subtitle_downloads(server, new_page, seed_recording):
    rid = seed_recording("Subtitles", MEETING_BN)
    page, errors = _strict_page(new_page)
    login(page, server, HOST)
    page.goto(f"{server}/recordings/{rid}")
    page.wait_for_selector("#transcript-lines .ts-line")
    with page.expect_download() as dl:
        page.click("#btn-download-srt")
    srt = open(dl.value.path(), encoding="utf-8-sig").read()
    assert dl.value.suggested_filename.endswith("-subtitles.srt")
    assert srt.startswith("1\n00:00:00,000 --> 00:00:04,000\nHana Host: ")
    with page.expect_download() as dl:
        page.click("#btn-download-vtt")
    assert open(dl.value.path(), encoding="utf-8-sig").read().startswith("WEBVTT\n\n00:00:00.000 --> ")
    _no_errors(errors)


def test_host_corrects_a_line_and_it_stays_corrected(server, new_page, seed_recording):
    rid = seed_recording("Correct me", MEETING_BN)
    page, errors = _strict_page(new_page)
    login(page, server, HOST)
    page.goto(f"{server}/recordings/{rid}")
    page.wait_for_selector("#transcript-lines .ts-line")
    page.click("#btn-edit-transcript")
    box = page.locator("#transcript-lines .ts-edit").nth(1)
    box.fill("আমরা ঠিক করলাম ওয়েবসাইট পনেরো তারিখে লঞ্চ হবে।")
    page.click("#btn-save-edit")
    page.wait_for_selector("#transcript-lines .ts-edited")
    assert "Saved 1 change" in page.inner_text("#edit-status")
    page.reload()
    page.wait_for_selector("#transcript-lines .ts-edited")
    assert "ঠিক করলাম" in page.locator("#transcript-lines .ts-line").nth(1).inner_text()
    assert "Corrected by hand on" in page.inner_text("#edit-status")
    _no_errors(errors)


def test_admin_tools_pages(server, new_page):
    page, errors = _strict_page(new_page)
    login(page, server, ADMIN)
    page.goto(f"{server}/admin/vocabulary")
    page.fill("#rules", "see soft => CSoft\nLiveKit")
    page.click("button:has-text('Save vocabulary')")
    page.wait_for_selector("text=Saved.")
    assert "1 correction, 1 listening term" in page.inner_text("main")
    page.click("a:has-text('System status')")
    page.wait_for_selector("text=Reachable")
    page.click("a:has-text('Audit log')")
    page.wait_for_selector("code:has-text('admin.vocabulary')")
    with page.expect_download() as dl:
        page.click("a:has-text('Download CSV')")
    assert "admin.vocabulary" in open(dl.value.path(), encoding="utf-8-sig").read()
    _no_errors(errors)
