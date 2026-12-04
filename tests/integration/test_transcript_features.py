"""Speaker names, hand corrections and the company vocabulary on real requests, plus the admin
system and audit pages."""
from __future__ import annotations

from sqlalchemy import select

from app.models import AuditLog, Recording
from tests.integration.test_recordings import (
    H,
    _recording_with_two_parts,
    _wait_for_transcript,
)


def _two_lines_per_part(monkeypatch, texts=("first line", "second line")):
    from app.services import transcription

    def wrapped(data, suffix, language="auto", vocabulary=None):
        raw = [{"start": 0.0, "end": 1.0, "text": texts[0], "confidence": 0.9},
               {"start": 1.5, "end": 2.5, "text": texts[1], "confidence": 0.2}]
        segments = transcription.clean_segments(raw, vocabulary)
        return transcription.PartText(" ".join(s["text"] for s in segments), segments)

    monkeypatch.setattr(transcription, "_transcribe_local", wrapped)


async def _ready(hc, rid):
    assert (await hc.post(f"/recordings/{rid}/transcript", headers=H(hc))).status_code == 202
    done = await _wait_for_transcript(hc, rid)
    assert done["status"] == "ready", done
    return done


async def test_speaker_turns_put_names_on_transcript_lines(login_as, make_user, make_meeting, session, storage, monkeypatch):
    _two_lines_per_part(monkeypatch)
    rid, hc, ic, oc, ac = await _recording_with_two_parts(login_as, make_user, make_meeting, session, storage)
    turns = [{"name": "Karim", "start": 0, "end": 1.2}, {"name": "Rahim", "start": 1.4, "end": 2.6},
             {"name": "Karim", "start": 3.0, "end": 4.1}, {"name": "", "start": 5, "end": 6}]
    r = await hc.post(f"/api/recordings/{rid}/speakers", headers=H(hc), json={"turns": turns})
    assert r.status_code == 200 and r.json() == {"ok": True, "turns": 3}
    done = await _ready(hc, rid)
    # part 2 starts at 3 s (part 1 lasts 3 s): its first line is Karim's second turn
    assert [(s["at"], s.get("speaker")) for s in done["segments"]] == [
        (0.0, "Karim"), (1.5, "Rahim"), (3.0, "Karim"), (4.5, None)
    ]
    assert done["segments"][0]["end_at"] == 1.0 and done["segments"][1]["confidence"] == 0.2


async def test_only_the_recording_maker_or_an_admin_may_send_speaker_turns(
    login_as, make_user, make_meeting, session, storage
):
    rid, hc, ic, oc, ac = await _recording_with_two_parts(login_as, make_user, make_meeting, session, storage)
    body = {"turns": [{"name": "A", "start": 0, "end": 1}]}
    assert (await ic.post(f"/api/recordings/{rid}/speakers", headers=H(ic), json=body)).status_code == 403
    assert (await oc.post(f"/api/recordings/{rid}/speakers", headers=H(oc), json=body)).status_code == 404
    assert (await ac.post(f"/api/recordings/{rid}/speakers", headers=H(ac), json=body)).status_code == 200
    assert (await hc.post(f"/api/recordings/{rid}/speakers", json=body)).status_code == 403  # no CSRF token
    too_many = {"turns": [{"name": "A", "start": i, "end": i + 0.5} for i in range(5001)]}
    assert (await hc.post(f"/api/recordings/{rid}/speakers", headers=H(hc), json=too_many)).status_code == 422


async def test_hand_corrections_are_saved_audited_and_shown(login_as, make_user, make_meeting, session, storage, monkeypatch):
    _two_lines_per_part(monkeypatch)
    rid, hc, ic, oc, ac = await _recording_with_two_parts(login_as, make_user, make_meeting, session, storage)
    await _ready(hc, rid)
    edit = {"edits": [{"part": 2, "index": 1, "text": "  corrected   words "}]}
    assert (await ic.patch(f"/recordings/{rid}/transcript", headers=H(ic), json=edit)).status_code == 403
    assert (await oc.patch(f"/recordings/{rid}/transcript", headers=H(oc), json=edit)).status_code == 404
    r = await hc.patch(f"/recordings/{rid}/transcript", headers=H(hc), json=edit)
    assert r.status_code == 200 and r.json() == {"ok": True, "changed": 1}, r.text

    got = (await hc.get(f"/recordings/{rid}/transcript")).json()
    assert got["edited"] is True
    assert got["text"] == "first line second line first line corrected words"
    assert got["segments"][3]["text"] == "corrected words" and got["segments"][3]["edited"] is True
    rec = (await session.execute(select(Recording))).scalar_one()
    await session.refresh(rec)
    part2 = next(p for p in rec.parts if p.part_number == 2)
    await session.refresh(part2)
    assert part2.transcript_segments[1]["original"] == "second line"
    assert part2.transcript_text == "first line corrected words"
    actions = (await session.execute(select(AuditLog.action))).scalars().all()
    assert "recording.transcript_edit" in actions

    page = await hc.get(f"/recordings/{rid}")
    assert "Corrected by hand on" in page.text

    # Regenerating replaces the corrections, as the button's warning says.
    await _ready(hc, rid)
    got = (await hc.get(f"/recordings/{rid}/transcript")).json()
    assert got["edited"] is False and "corrected words" not in got["text"]


async def test_clearing_a_line_removes_it_from_the_transcript(login_as, make_user, make_meeting, session, storage, monkeypatch):
    _two_lines_per_part(monkeypatch)
    rid, hc, *_ = await _recording_with_two_parts(login_as, make_user, make_meeting, session, storage)
    await _ready(hc, rid)
    r = await hc.patch(f"/recordings/{rid}/transcript", headers=H(hc), json={"edits": [{"part": 1, "index": 0, "text": ""}]})
    assert r.status_code == 200
    got = (await hc.get(f"/recordings/{rid}/transcript")).json()
    assert [s["text"] for s in got["segments"]] == ["second line", "first line", "second line"]
    assert got["segments"][0]["index"] == 1  # indexes still point at the stored lines


async def test_bad_corrections_are_refused(login_as, make_user, make_meeting, session, storage, monkeypatch):
    _two_lines_per_part(monkeypatch)
    rid, hc, *_ = await _recording_with_two_parts(login_as, make_user, make_meeting, session, storage)
    edit = {"edits": [{"part": 1, "index": 0, "text": "x"}]}
    assert (await hc.patch(f"/recordings/{rid}/transcript", headers=H(hc), json=edit)).status_code == 409  # none yet
    await _ready(hc, rid)
    for bad in ({"edits": []}, {"edits": [{"part": 7, "index": 0, "text": "x"}]},
                {"edits": [{"part": 1, "index": 0, "text": "x" * 2001}]}, {"nope": 1}):
        headers = {**H(hc), "Accept": "application/json"}  # as transcript.js sends it
        assert (await hc.patch(f"/recordings/{rid}/transcript", headers=headers, json=bad)).status_code == 422, bad
    assert (await hc.patch(f"/recordings/{rid}/transcript", json=edit)).status_code == 403  # CSRF


async def test_admin_vocabulary_fixes_new_transcripts(login_as, make_user, make_meeting, session, storage, monkeypatch):
    _two_lines_per_part(monkeypatch, ("welcome to see soft", "live kit works"))
    rid, hc, ic, oc, ac = await _recording_with_two_parts(login_as, make_user, make_meeting, session, storage)
    assert (await hc.get("/admin/vocabulary")).status_code == 403
    assert (await hc.post("/admin/vocabulary", headers=H(hc), data={"rules": "a => b"})).status_code == 403

    bad = await ac.post("/admin/vocabulary", headers=H(ac), data={"rules": "oops =>"})
    assert bad.status_code == 422 and "Not saved" in bad.text
    r = await ac.post("/admin/vocabulary", headers=H(ac), data={"rules": "see soft => CSoft\nlive kit => LiveKit\nConfidence"})
    assert r.status_code == 200 and "Saved." in r.text
    page = await ac.get("/admin/vocabulary")
    assert "see soft =&gt; CSoft" in page.text and "2 corrections, 1 listening term" in page.text

    done = await _ready(hc, rid)
    assert done["text"] == "welcome to CSoft LiveKit works welcome to CSoft LiveKit works"
    actions = (await session.execute(select(AuditLog.action))).scalars().all()
    assert "admin.vocabulary" in actions


async def test_admin_system_page_shows_health_and_usage(login_as, make_user):
    admin, member = await make_user("a@x.com", "admin"), await make_user("m@x.com")
    ac, mc = await login_as(admin), await login_as(member)
    assert (await mc.get("/admin/system")).status_code == 403
    page = await ac.get("/admin/system")
    assert page.status_code == 200
    for text in ("Database", "Reachable", "Transcription", "Built-in model", "Storage", "Active accounts"):
        assert text in page.text, text
    assert 'style="' not in page.text  # strict CSP: no inline styles


async def test_admin_audit_log_filters_pages_and_exports_safely(login_as, make_user, session):
    admin = await make_user("a@x.com", "admin")
    ac = await login_as(admin)
    session.add(AuditLog(action="recording.view", details={"note": "=HYPERLINK(\"x\")"}))
    for _ in range(55):
        session.add(AuditLog(action="meeting.create"))
    await session.commit()

    page = await ac.get("/admin/audit")
    assert page.status_code == 200 and "Older" in page.text and "meeting.create" in page.text
    assert '<option value="login."' in page.text  # one filter per kind of action
    assert "Newer" in (await ac.get("/admin/audit?page=2")).text
    filtered = await ac.get("/admin/audit?action=recording.")
    assert "recording.view" in filtered.text and "meeting.create" not in filtered.text
    wildcard = await ac.get("/admin/audit?action=%25")  # a LIKE wildcard is matched literally
    assert "meeting.create" not in wildcard.text

    csv = await ac.get("/admin/audit.csv?action=recording.")
    assert csv.status_code == 200 and csv.headers["content-type"].startswith("text/csv")
    assert "attachment" in csv.headers["content-disposition"]
    assert "'=HYPERLINK" not in csv.text  # details start with "note:", so no formula cell
    body = csv.text.lstrip("﻿").splitlines()
    assert body[0] == "time_utc,actor,action,target_type,target_id,ip,details"
    assert any("recording.view" in line for line in body[1:])
    assert (await ac.get("/admin/audit?page=0")).status_code == 404  # bad page number (HTML pages show 404)


async def test_csv_cells_that_look_like_formulas_are_neutralised():
    from app.routers.admin_tools import _csv_cell

    assert _csv_cell("=1+1") == "'=1+1" and _csv_cell("+x") == "'+x" and _csv_cell("@a") == "'@a"
    assert _csv_cell("plain") == "plain" and _csv_cell(None) == ""


async def test_admin_tabs_appear_on_every_admin_page(login_as, make_user):
    ac = await login_as(await make_user("a@x.com", "admin"))
    for url in ("/admin/users", "/admin/vocabulary", "/admin/system", "/admin/audit"):
        text = (await ac.get(url)).text
        assert 'aria-label="Admin sections"' in text and 'aria-current="page"' in text, url
    assert (await ac.get("/admin/", follow_redirects=False)).headers["location"] == "/admin/users"
