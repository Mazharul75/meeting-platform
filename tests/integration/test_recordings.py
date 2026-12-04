import hashlib

from sqlalchemy import select

from app.models import AuditLog, Meeting, Notification, Recording, RecordingPart


def H(c):
    return {"X-CSRF-Token": c.csrf}


async def start(c, m, consent=True, mime="video/webm;codecs=vp9,opus"):
    return await c.post(f"/api/meetings/{m.id}/recordings", headers=H(c), json={"mime_type": mime, "consent": consent})


async def upload_part(c, storage, rid, n, data: bytes, dur=1000):
    r = await c.post(f"/api/recordings/{rid}/parts/{n}/upload-url", headers=H(c))
    assert r.status_code == 200, r.text
    from app.models import RecordingPart  # noqa: F401

    return r


async def put_and_complete(c, session, storage, rid, n, data: bytes, dur=1000, claimed=None):
    up = await upload_part(c, storage, rid, n, data)
    part = (await session.execute(select(RecordingPart).where(RecordingPart.part_number == n))).scalars().all()[-1]
    storage.put(part.storage_path, data)
    return await c.post(f"/api/recordings/{rid}/parts/{n}/complete", headers=H(c),
                        json={"size_bytes": claimed or len(data), "duration_ms": dur, "sha256": hashlib.sha256(data).hexdigest()}), up


async def test_consent_and_host_only_start(login_as, make_user, make_meeting, session):
    host, inv, other = await make_user("h@x.com"), await make_user("i@x.com"), await make_user("o@x.com")
    m = await make_meeting(host, [inv])
    hc, ic, oc = await login_as(host), await login_as(inv), await login_as(other)
    assert (await start(hc, m, consent=False)).json() == {"error": "consent_required"}  # server-side gate
    assert (await start(ic, m)).status_code == 403  # REC-02: invited staff
    assert (await start(oc, m)).status_code == 404
    assert (await start(hc, m, mime="application/pdf")).status_code == 400
    r = await start(hc, m)
    assert r.status_code == 201 and r.json()["mime_type"] == "video/webm" and r.json()["part_seconds"] == 240
    await session.refresh(m)
    assert m.status == "live"
    actions = [a for (a,) in (await session.execute(select(AuditLog.action))).all()]
    assert "recording.consent" in actions and "recording.start" in actions
    audio = await start(hc, m, mime="audio/mp4")
    assert audio.json()["mime_type"] == "video/mp4"  # bucket only accepts video/* types


async def test_admin_who_is_not_host_can_also_record(login_as, make_user, make_meeting):
    # Admin is a full superuser - same reach as the host, in any meeting.
    admin, host = await make_user("a@x.com", "admin"), await make_user("h@x.com")
    m = await make_meeting(host)
    assert (await start(await login_as(admin), m)).status_code == 201


async def test_full_upload_flow_and_path_chosen_by_server(login_as, make_user, make_meeting, session, storage):
    host = await make_user("h@x.com")
    m = await make_meeting(host)
    c = await login_as(host)
    rid = (await start(c, m)).json()["recording_id"]
    r1, up1 = await put_and_complete(c, session, storage, rid, 1, b"a" * 1000, 4000)
    r2, _ = await put_and_complete(c, session, storage, rid, 2, b"b" * 500, 2000)
    assert r1.json() == {"status": "verified"} and r2.status_code == 200
    paths = [p for p, _ in storage.upload_requests]
    assert paths[0] == f"recordings/{m.id}/{rid}/part-0001.webm" and paths[1].endswith("part-0002.webm")
    assert up1.json()["body_kind"] == "raw" and storage.upload_requests[0][1] is True
    # finish is idempotent (REC-05)
    for _ in range(2):
        f = await c.post(f"/api/recordings/{rid}/finish", headers=H(c), json={"parts_expected": 2})
        assert f.json() == {"status": "ready", "missing": []}
    rec = (await session.execute(select(Recording))).scalar_one()
    await session.refresh(rec)
    assert rec.status == "ready" and rec.total_bytes == 1500 and rec.total_duration_ms == 6000
    # a verified part cannot be re-issued an upload link (part 2 cannot overwrite part 1, nor itself)
    again = await c.post(f"/api/recordings/{rid}/parts/1/upload-url", headers=H(c))
    assert again.status_code == 409 and again.json() == {"error": "already_verified"}
    # retrying complete is safe
    part = (await session.execute(select(RecordingPart).where(RecordingPart.part_number == 1))).scalar_one()
    retry = await c.post(f"/api/recordings/{rid}/parts/1/complete", headers=H(c),
                         json={"size_bytes": 1000, "duration_ms": 4000, "sha256": "a" * 64})
    assert retry.status_code == 200 and part.status == "verified"


async def test_upload_verification_failures(login_as, make_user, make_meeting, session, storage):
    host = await make_user("h@x.com")
    m = await make_meeting(host)
    c = await login_as(host)
    rid = (await start(c, m)).json()["recording_id"]
    await upload_part(c, storage, rid, 1, b"")
    ok = {"size_bytes": 10, "duration_ms": 1, "sha256": "a" * 64}
    # file never uploaded (UPL-02/03)
    assert (await c.post(f"/api/recordings/{rid}/parts/1/complete", headers=H(c), json=ok)).json() == {"error": "not_in_storage"}
    # wrong size
    r, _ = await put_and_complete(c, session, storage, rid, 2, b"x" * 20, claimed=25)
    assert r.status_code == 409 and r.json() == {"error": "size_mismatch"}
    part2 = (await session.execute(select(RecordingPart).where(RecordingPart.part_number == 2))).scalar_one()
    await session.refresh(part2)
    assert part2.status == "uploaded"  # not verified
    # complete for a part that never asked for a link
    assert (await c.post(f"/api/recordings/{rid}/parts/9/complete", headers=H(c), json=ok)).status_code == 404
    # bad inputs
    assert (await c.post(f"/api/recordings/{rid}/parts/0/upload-url", headers=H(c))).status_code == 404
    assert (await c.post(f"/api/recordings/{rid}/parts/501/upload-url", headers=H(c))).status_code == 404
    assert (await c.post(f"/api/recordings/{rid}/parts/1/complete", headers=H(c), json={**ok, "size_bytes": 0})).status_code == 422
    assert (await c.post(f"/api/recordings/{rid}/parts/1/complete", headers=H(c), json={**ok, "sha256": "z" * 64})).status_code == 422
    # missing part 1 and 2 -> partial with the missing numbers; failed when nothing recorded
    f = await c.post(f"/api/recordings/{rid}/finish", headers=H(c), json={"parts_expected": 3})
    assert f.json() == {"status": "partial", "missing": [1, 2, 3]}
    assert (await c.post(f"/api/recordings/{rid}/finish", headers=H(c), json={"parts_expected": 0})).json()["status"] == "failed"


async def test_partial_recovers_to_ready_after_late_upload(login_as, make_user, make_meeting, session, storage):
    host = await make_user("h@x.com")
    m = await make_meeting(host)
    c = await login_as(host)
    rid = (await start(c, m)).json()["recording_id"]
    await put_and_complete(c, session, storage, rid, 1, b"a" * 10)
    assert (await c.post(f"/api/recordings/{rid}/finish", headers=H(c), json={"parts_expected": 2})).json()["status"] == "partial"
    await put_and_complete(c, session, storage, rid, 2, b"b" * 10)
    assert (await c.post(f"/api/recordings/{rid}/finish", headers=H(c), json={"parts_expected": 2})).json()["status"] == "ready"


async def test_recording_api_hidden_from_others(login_as, make_user, make_meeting, session, storage):
    host, inv, other = await make_user("h@x.com"), await make_user("i@x.com"), await make_user("o@x.com")
    m = await make_meeting(host, [inv])
    hc = await login_as(host)
    rid = (await start(hc, m)).json()["recording_id"]
    body = {"size_bytes": 1, "duration_ms": 1, "sha256": "a" * 64}
    oc, ic = await login_as(other), await login_as(inv)
    for c, code in ((oc, 404), (ic, 403)):
        assert (await c.post(f"/api/recordings/{rid}/parts/1/upload-url", headers=H(c))).status_code == code
        assert (await c.post(f"/api/recordings/{rid}/parts/1/complete", headers=H(c), json=body)).status_code == code
        assert (await c.post(f"/api/recordings/{rid}/finish", headers=H(c), json={"parts_expected": 1})).status_code == code
        assert (await c.post(f"/api/recordings/{rid}/note", headers=H(c), json={"code": "tab_hidden"})).status_code == code
    assert storage.upload_requests == []


async def test_library_playback_download_delete(login_as, make_user, make_meeting, session, storage):
    host, inv, other, admin = (await make_user("h@x.com"), await make_user("i@x.com"), await make_user("o@x.com"),
                               await make_user("a@x.com", "admin"))
    m = await make_meeting(host, [inv], title="Board review")
    hc = await login_as(host)
    rid = (await start(hc, m)).json()["recording_id"]
    await put_and_complete(hc, session, storage, rid, 1, b"a" * 100, 3000)
    await put_and_complete(hc, session, storage, rid, 2, b"b" * 100, 3000)
    await hc.post(f"/api/recordings/{rid}/finish", headers=H(hc), json={"parts_expected": 2})
    ic, oc, ac = await login_as(inv), await login_as(other), await login_as(admin)

    # library lists only what the user may see
    assert "Board review" in (await hc.get("/recordings")).text
    assert "Board review" in (await ic.get("/recordings")).text
    assert "Board review" in (await ac.get("/recordings")).text
    assert "Board review" not in (await oc.get("/recordings")).text
    assert "Board review" not in (await oc.get("/")).text
    partial = await hc.get("/recordings", headers={"HX-Request": "true"})
    assert "<html" not in partial.text and "Board review" in partial.text

    # playback: allowed roles get short-lived signed links; others 404 (AC-09)
    for c in (hc, ic, ac):
        page = await c.get(f"/recordings/{rid}")
        assert page.status_code == 200 and "player-config" in page.text and "part-0001.webm" in page.text
    assert (await oc.get(f"/recordings/{rid}")).status_code == 404
    assert (await oc.get(f"/api/recordings/{rid}/parts")).status_code == 404
    assert all(ttl == 600 for _, ttl in storage.download_requests)  # expire within 10 minutes
    links = (await hc.get(f"/api/recordings/{rid}/parts")).json()["parts"]
    assert [p["n"] for p in links] == [1, 2] and links[0]["duration_ms"] == 3000

    # download: host and admin yes, invited no, other 404 (DL-01)
    url = f"/recordings/{rid}/parts/1/download"
    for c, code in ((hc, 303), (ac, 303), (ic, 403), (oc, 404)):
        assert (await c.get(url)).status_code == code
    r = await hc.get(url)
    assert "storage.test/download" in r.headers["location"] and "Board-review" in r.headers["location"]
    assert (await hc.get(f"/recordings/{rid}/parts/7/download")).status_code == 404

    # delete: invited/other refused, host removes files and marks deleted
    assert (await ic.delete(f"/recordings/{rid}", headers=H(ic))).status_code == 403
    assert (await oc.delete(f"/recordings/{rid}", headers=H(oc))).status_code == 404
    assert len(storage.files) == 2
    assert (await hc.delete(f"/recordings/{rid}", headers=H(hc))).status_code == 204
    assert storage.files == {}
    rec = (await session.execute(select(Recording))).scalar_one()
    await session.refresh(rec)
    assert rec.status == "deleted"
    assert (await hc.get(f"/recordings/{rid}")).status_code == 404
    assert "Board review" not in (await hc.get("/recordings")).text
    actions = [a for (a,) in (await session.execute(select(AuditLog.action))).all()]
    for a in ("recording.view", "recording.download", "recording.delete", "recording.finish"):
        assert a in actions


async def test_storage_meter_counts_only_live_recordings(login_as, make_user, make_meeting, session, storage):
    host = await make_user("h@x.com")
    m = await make_meeting(host)
    c = await login_as(host)
    rid = (await start(c, m)).json()["recording_id"]
    await put_and_complete(c, session, storage, rid, 1, b"z" * 2048)
    await c.post(f"/api/recordings/{rid}/finish", headers=H(c), json={"parts_expected": 1})
    assert "2.0 KB used" in (await c.get("/")).text
    await c.delete(f"/recordings/{rid}", headers=H(c))
    assert "0 B used" in (await c.get("/")).text


async def test_note_endpoint_whitelist(login_as, make_user, make_meeting, session):
    host = await make_user("h@x.com")
    m = await make_meeting(host)
    c = await login_as(host)
    rid = (await start(c, m)).json()["recording_id"]
    assert (await c.post(f"/api/recordings/{rid}/note", headers=H(c), json={"code": "tab_hidden"})).status_code == 200
    assert (await c.post(f"/api/recordings/{rid}/note", headers=H(c), json={"code": "<script>"})).status_code == 422
    notes = (await session.execute(select(AuditLog).where(AuditLog.action == "recording.note"))).scalars().all()
    assert len(notes) == 1 and notes[0].details == {"code": "tab_hidden"}
    assert isinstance(m, Meeting)


async def test_rate_limit_on_upload_urls(login_as, make_user, make_meeting):
    host = await make_user("h@x.com")
    m = await make_meeting(host)
    c = await login_as(host)
    rid = (await start(c, m)).json()["recording_id"]
    codes = {(await c.post(f"/api/recordings/{rid}/parts/1/upload-url", headers=H(c))).status_code for _ in range(245)}
    assert 429 in codes


async def _wait_for_transcript(c, rid, tries=100):
    import asyncio

    for _ in range(tries):
        got = (await c.get(f"/recordings/{rid}/transcript")).json()
        if got["status"] != "processing":
            return got
        await asyncio.sleep(0.05)
    raise AssertionError("transcript never finished")


async def _recording_with_two_parts(login_as, make_user, make_meeting, session, storage):
    host, inv, other, admin = (await make_user("h@x.com"), await make_user("i@x.com"), await make_user("o@x.com"),
                               await make_user("a@x.com", "admin"))
    m = await make_meeting(host, [inv])
    hc = await login_as(host)
    rid = (await start(hc, m)).json()["recording_id"]
    await put_and_complete(hc, session, storage, rid, 1, b"a" * 100, 3000)
    await put_and_complete(hc, session, storage, rid, 2, b"b" * 100, 3000)
    await hc.post(f"/api/recordings/{rid}/finish", headers=H(hc), json={"parts_expected": 2})
    return rid, hc, await login_as(inv), await login_as(other), await login_as(admin)


def _fake_local_model(monkeypatch, fn):
    """Replaces only the built-in Whisper call; the real job, threading and saving still run.
    `fn` returns the part's text, which becomes one timed line starting at 0 s."""
    from app.services import transcription

    def wrapped(data, suffix, language="auto", vocabulary=None):
        text = fn(data, suffix)
        return transcription.PartText(text=text, segments=[{"start": 0.0, "text": text}])

    monkeypatch.setattr(transcription, "_transcribe_local", wrapped)


async def test_transcript_is_free_host_and_admin_only(login_as, make_user, make_meeting, session, storage, monkeypatch):
    calls = []

    def fake_model(data, suffix):
        calls.append((data, suffix))
        return "hello from the fake model"

    _fake_local_model(monkeypatch, fake_model)
    rid, hc, ic, oc, ac = await _recording_with_two_parts(login_as, make_user, make_meeting, session, storage)

    for c, code in ((ic, 403), (oc, 404)):
        assert (await c.post(f"/recordings/{rid}/transcript", headers=H(c))).status_code == code

    r = await hc.post(f"/recordings/{rid}/transcript", headers=H(hc))
    assert r.status_code == 202 and r.json() == {"status": "processing"}  # runs in the background
    done = await _wait_for_transcript(hc, rid)
    assert done == {
        "status": "ready",
        "text": "hello from the fake model hello from the fake model",
        # each part's lines on the whole recording's timeline: part 2 starts after part 1's 3 s
        "segments": [
            {"part": 1, "index": 0, "start": 0.0, "at": 0.0, "text": "hello from the fake model"},
            {"part": 2, "index": 0, "start": 0.0, "at": 3.0, "text": "hello from the fake model"},
        ],
        "edited": False,
        "error": None,
        "parts_done": 2,
        "parts_total": 2,
        "language": "auto",
    }
    assert [d for d, _ in calls] == [b"a" * 100, b"b" * 100]  # one call per verified part, in order

    for c, code in ((hc, 200), (ac, 200), (ic, 403), (oc, 404)):
        assert (await c.get(f"/recordings/{rid}/transcript")).status_code == code
    rec = (await session.execute(select(Recording))).scalar_one()
    await session.refresh(rec)
    assert rec.transcript_status == "ready"
    actions = [a for (a,) in (await session.execute(select(AuditLog.action))).all()]
    assert "recording.transcript" in actions
    # whoever asked for the transcript is told when it is ready (the bell in the top bar)
    note = (await session.execute(select(Notification).where(Notification.kind == "transcript"))).scalar_one()
    assert note.link == f"/recordings/{rid}" and "is ready" in note.text


async def test_transcript_runs_off_the_event_loop(login_as, make_user, make_meeting, session, storage, monkeypatch):
    # The blocking Whisper call must run in a worker thread - on the main thread it freezes the
    # whole server, so Render's health check times out and restarts the service.
    import threading

    seen = []

    def fake_model(data, suffix):
        seen.append(threading.current_thread() is threading.main_thread())
        return "x"

    _fake_local_model(monkeypatch, fake_model)
    rid, hc, *_ = await _recording_with_two_parts(login_as, make_user, make_meeting, session, storage)
    await hc.post(f"/recordings/{rid}/transcript", headers=H(hc))
    await _wait_for_transcript(hc, rid)
    assert seen == [False, False]


async def test_pressing_generate_again_while_running_starts_no_second_job(
    login_as, make_user, make_meeting, session, storage, monkeypatch
):
    import asyncio
    import threading

    calls = []
    release = threading.Event()

    def slow_model(data, suffix):
        calls.append(data)
        release.wait(5)  # hold the first part until the second press has been answered
        return "x"

    _fake_local_model(monkeypatch, slow_model)
    rid, hc, *_ = await _recording_with_two_parts(login_as, make_user, make_meeting, session, storage)
    assert (await hc.post(f"/recordings/{rid}/transcript", headers=H(hc))).status_code == 202
    for _ in range(100):
        if calls:
            break
        await asyncio.sleep(0.02)
    second = await hc.post(f"/recordings/{rid}/transcript", headers=H(hc))
    assert second.status_code == 202 and second.json() == {"status": "processing"}
    release.set()
    assert (await _wait_for_transcript(hc, rid))["status"] == "ready"
    assert len(calls) == 2  # each part once, not twice


async def test_failed_transcript_reports_why_and_resumes_without_redoing_parts(
    login_as, make_user, make_meeting, session, storage, monkeypatch
):
    calls = []

    def part_two_fails(data, suffix):
        calls.append(data)
        if data.startswith(b"b"):
            raise RuntimeError("model blew up")
        return "first part"

    _fake_local_model(monkeypatch, part_two_fails)
    rid, hc, *_ = await _recording_with_two_parts(login_as, make_user, make_meeting, session, storage)
    await hc.post(f"/recordings/{rid}/transcript", headers=H(hc))
    failed = await _wait_for_transcript(hc, rid)
    assert failed["status"] == "failed" and failed["text"] is None
    assert failed["error"] == "The transcript could not be made. Please try again."
    assert (failed["parts_done"], failed["parts_total"]) == (1, 2)  # part 1 was kept

    calls.clear()
    _fake_local_model(monkeypatch, lambda d, s: calls.append(d) or "second part")
    await hc.post(f"/recordings/{rid}/transcript", headers=H(hc))
    done = await _wait_for_transcript(hc, rid)
    assert done["text"] == "first part second part" and done["error"] is None
    assert calls == [b"b" * 100]  # only the unfinished part was transcribed again


async def test_generating_again_after_success_starts_afresh(
    login_as, make_user, make_meeting, session, storage, monkeypatch
):
    _fake_local_model(monkeypatch, lambda d, s: "old")
    rid, hc, *_ = await _recording_with_two_parts(login_as, make_user, make_meeting, session, storage)
    await hc.post(f"/recordings/{rid}/transcript", headers=H(hc))
    await _wait_for_transcript(hc, rid)
    _fake_local_model(monkeypatch, lambda d, s: "new")
    await hc.post(f"/recordings/{rid}/transcript", headers=H(hc))
    assert (await _wait_for_transcript(hc, rid))["text"] == "new new"


async def test_lost_built_in_job_is_reported_as_failed(login_as, make_user, make_meeting, session, storage):
    # "processing" in the database but no job running here = the server restarted mid-way. With
    # the built-in model that may have been an out-of-memory crash, so it is not restarted.
    rid, hc, *_ = await _recording_with_two_parts(login_as, make_user, make_meeting, session, storage)
    rec = (await session.execute(select(Recording))).scalar_one()
    rec.transcript_status = "processing"
    await session.commit()
    got = (await hc.get(f"/recordings/{rid}/transcript")).json()
    assert got["status"] == "failed" and got["error"]


def _use_worker(monkeypatch, url="https://w.trycloudflare.com"):
    """Pretends a worker token is configured and the worker is at `url` ("" = no address)."""
    from app.services import worker_registry

    monkeypatch.setattr(worker_registry, "worker_configured", lambda: True)

    async def current_url(db):
        return url

    monkeypatch.setattr(worker_registry, "current_url", current_url)


async def test_lost_worker_job_resumes_by_itself(login_as, make_user, make_meeting, session, storage, monkeypatch):
    from app.services import transcription

    _use_worker(monkeypatch)
    sent = []

    async def healthy(url):
        return None

    async def fake_part(data, suffix, worker_url="", key="", language="auto", vocabulary=None):
        sent.append((worker_url, key))
        return transcription.PartText("resumed")

    monkeypatch.setattr(transcription, "check_worker", healthy)
    monkeypatch.setattr(transcription, "transcribe_part", fake_part)
    rid, hc, *_ = await _recording_with_two_parts(login_as, make_user, make_meeting, session, storage)
    rec = (await session.execute(select(Recording))).scalar_one()
    rec.transcript_status = "processing"  # as left behind by a restart mid-way
    await session.commit()
    assert (await hc.get(f"/recordings/{rid}/transcript")).json()["status"] == "processing"
    assert (await _wait_for_transcript(hc, rid))["text"] == "resumed resumed"
    assert {u for u, _ in sent} == {"https://w.trycloudflare.com"} and len({k for _, k in sent}) == 2


async def test_worker_offline_fails_fast_with_a_clear_message(
    login_as, make_user, make_meeting, session, storage, monkeypatch
):
    _use_worker(monkeypatch, url="")  # token configured, but the office PC never reported in
    rid, hc, *_ = await _recording_with_two_parts(login_as, make_user, make_meeting, session, storage)
    await hc.post(f"/recordings/{rid}/transcript", headers=H(hc))
    got = await _wait_for_transcript(hc, rid)
    assert got["status"] == "failed" and "offline" in got["error"]


async def test_transcript_refused_until_a_recording_exists(login_as, make_user, make_meeting, session):
    host = await make_user("h@x.com")
    m = await make_meeting(host)
    c = await login_as(host)
    rid = (await start(c, m)).json()["recording_id"]
    r = await c.post(f"/recordings/{rid}/transcript", headers=H(c))
    assert r.status_code == 409 and r.json() == {"error": "no_recording"}


async def test_insights_follow_transcript_access_and_need_a_transcript(
    login_as, make_user, make_meeting, session, storage, monkeypatch
):
    text = "Today we will discuss the budget. We decided to approve the budget. Sara will send the report by Friday."
    _fake_local_model(monkeypatch, lambda d, s: text)
    rid, hc, ic, oc, ac = await _recording_with_two_parts(login_as, make_user, make_meeting, session, storage)
    assert (await hc.get(f"/recordings/{rid}/insights")).status_code == 409  # no transcript yet
    await hc.post(f"/recordings/{rid}/transcript", headers=H(hc))
    await _wait_for_transcript(hc, rid)
    got = await hc.get(f"/recordings/{rid}/insights")
    assert got.status_code == 200
    body = got.json()
    assert set(body) == {"agenda", "key_points", "decisions", "action_items"}
    assert body["decisions"] and body["action_items"][0]["owner"] == "Sara"
    for c, code in ((ac, 200), (ic, 403), (oc, 404)):
        assert (await c.get(f"/recordings/{rid}/insights")).status_code == code


async def test_finished_recording_takes_back_missing_parts_but_no_new_ones(login_as, make_user, make_meeting, session, storage):
    host = await make_user("h@x.com")
    m = await make_meeting(host)
    hc = await login_as(host)
    rid = (await start(hc, m)).json()["recording_id"]
    await put_and_complete(hc, session, storage, rid, 1, b"a" * 100, 3000)
    assert (await hc.post(f"/api/recordings/{rid}/finish", headers=H(hc), json={"parts_expected": 2})).json()["status"] == "partial"
    # Crash recovery: the missing part 2 can still arrive, and finishing again makes it complete.
    await put_and_complete(hc, session, storage, rid, 2, b"b" * 100, 3000)
    assert (await hc.post(f"/api/recordings/{rid}/finish", headers=H(hc), json={"parts_expected": 2})).json()["status"] == "ready"
    # But nothing beyond the declared parts may be added to a finished recording.
    r = await hc.post(f"/api/recordings/{rid}/parts/3/upload-url", headers=H(hc))
    assert r.status_code == 409 and r.json() == {"error": "recording_finished"}


async def test_recording_refused_when_storage_is_nearly_full(login_as, make_user, make_meeting, session, monkeypatch):
    from app.services import meetings as meeting_svc

    async def nearly_full(db):
        return 10**12

    monkeypatch.setattr(meeting_svc, "storage_used_bytes", nearly_full)
    host = await make_user("h@x.com")
    m = await make_meeting(host)
    r = await start(await login_as(host), m)
    assert r.status_code == 507 and r.json() == {"error": "storage_full"}


async def test_transcript_search_finds_words_only_for_hosts_and_admins(
    login_as, make_user, make_meeting, session, storage, monkeypatch
):
    text = "আজকের মিটিং এ আমরা এবিসি কোম্পানির পেমেন্ট নিয়ে কথা বললাম। Discount is 50% for ABC_corp."
    _fake_local_model(monkeypatch, lambda d, s: text)
    rid, hc, ic, oc, ac = await _recording_with_two_parts(login_as, make_user, make_meeting, session, storage)
    await hc.post(f"/recordings/{rid}/transcript", headers=H(hc))
    await _wait_for_transcript(hc, rid)

    found = (await hc.get("/recordings/transcript-search", params={"q": "পেমেন্ট"})).json()["results"]
    assert len(found) == 1 and found[0]["id"] == rid and found[0]["title"] == "Weekly sync"
    assert found[0]["match"] == "পেমেন্ট" and found[0]["before"].endswith("কোম্পানির ")
    assert (await ac.get("/recordings/transcript-search", params={"q": "পেমেন্ট"})).json()["results"]
    for c in (ic, oc):  # invited staff may play the recording but not read its transcript
        assert (await c.get("/recordings/transcript-search", params={"q": "পেমেন্ট"})).json() == {"results": []}

    async def search(q):
        return (await hc.get("/recordings/transcript-search", params={"q": q})).json()["results"]

    assert await search("50%") and not await search("5%x")  # % is a character, not a wildcard
    assert await search("abc_corp") and not await search("abc_xorp")
    assert await search("a") == []  # too short to be useful
    assert await search("discount") == await search("DISCOUNT")  # case does not matter


def test_snippet_marks_the_match_with_context():
    from app.routers.recordings import transcript_snippet

    snippet = transcript_snippet("x" * 200 + " budget " + "y" * 200, "BUDGET")
    assert snippet["match"] == "budget"
    assert snippet["before"].startswith("…") and snippet["after"].endswith("…")
    assert transcript_snippet("nothing here", "budget") is None


async def test_admin_cleanup_deletes_only_finished_recordings_past_retention(
    login_as, make_user, make_meeting, session, storage
):
    from datetime import timedelta

    from app.clock import utcnow

    host, admin = await make_user("h@x.com"), await make_user("a@x.com", "admin")
    m = await make_meeting(host)
    hc = await login_as(host)
    old_rid = (await start(hc, m)).json()["recording_id"]
    await put_and_complete(hc, session, storage, old_rid, 1, b"a" * 100, 3000)
    await hc.post(f"/api/recordings/{old_rid}/finish", headers=H(hc), json={"parts_expected": 1})
    new_rid = (await start(hc, m)).json()["recording_id"]
    await put_and_complete(hc, session, storage, new_rid, 1, b"b" * 100, 3000)
    await hc.post(f"/api/recordings/{new_rid}/finish", headers=H(hc), json={"parts_expected": 1})
    saving_rid = (await start(hc, m)).json()["recording_id"]  # still being recorded
    for rec in (await session.execute(select(Recording))).scalars():
        if str(rec.id) in (old_rid, saving_rid):
            rec.created_at = utcnow() - timedelta(days=200)
    await session.commit()
    old_path = (await session.execute(
        select(RecordingPart.storage_path).join(Recording).where(Recording.id == uuid_of(old_rid))
    )).scalar_one()

    assert (await hc.post("/admin/recordings/cleanup", headers=H(hc))).status_code == 403  # admins only
    ac = await login_as(admin)
    dashboard = (await ac.get("/")).text
    assert "Delete old recordings" in dashboard and "1 recording older than 90 days" in dashboard
    assert "Delete old recordings" not in (await hc.get("/")).text

    r = await ac.post("/admin/recordings/cleanup", headers=H(ac))
    assert r.status_code == 303 and r.headers["location"] == "/?cleaned=1"
    for rec in (await session.execute(select(Recording))).scalars():
        await session.refresh(rec)
    statuses = {str(rec.id): rec.status for rec in (await session.execute(select(Recording))).scalars()}
    assert statuses[old_rid] == "deleted" and statuses[new_rid] == "ready" and statuses[saving_rid] == "recording"
    assert await storage.stat(old_path) is None
    actions = [a for (a,) in (await session.execute(select(AuditLog.action))).all()]
    assert "recording.retention_cleanup" in actions
    assert "1 old recording deleted." in (await ac.get("/?cleaned=1")).text


def uuid_of(text):
    import uuid

    return uuid.UUID(text)



async def test_spoken_language_is_kept_and_sent_with_every_part(
    login_as, make_user, make_meeting, session, storage, monkeypatch
):
    from app.services import transcription

    seen = []

    def fake_model(data, suffix, language="auto", vocabulary=None):
        seen.append(language)
        return transcription.PartText("x", [{"start": 0.0, "text": "x"}])

    monkeypatch.setattr(transcription, "_transcribe_local", fake_model)
    rid, hc, *_ = await _recording_with_two_parts(login_as, make_user, make_meeting, session, storage)
    r = await hc.post(f"/recordings/{rid}/transcript", headers=H(hc), json={"language": "en"})
    assert r.status_code == 202
    done = await _wait_for_transcript(hc, rid)
    assert done["language"] == "en" and seen == ["en", "en"]
    bad = await hc.post(
        f"/recordings/{rid}/transcript", headers={**H(hc), "Accept": "application/json"}, json={"language": "fr"}
    )
    assert bad.status_code == 422
    # Pressed without a choice (older page): the stored language is used again.
    seen.clear()
    await hc.post(f"/recordings/{rid}/transcript", headers=H(hc))
    await _wait_for_transcript(hc, rid)
    assert seen == ["en", "en"]


async def test_changing_the_language_after_a_failure_starts_afresh(
    login_as, make_user, make_meeting, session, storage, monkeypatch
):
    calls = []

    def second_part_fails(data, suffix):
        calls.append(data)
        if data.startswith(b"b"):
            raise RuntimeError("boom")
        return "first"

    _fake_local_model(monkeypatch, second_part_fails)
    rid, hc, *_ = await _recording_with_two_parts(login_as, make_user, make_meeting, session, storage)
    await hc.post(f"/recordings/{rid}/transcript", headers=H(hc), json={"language": "bn"})
    assert (await _wait_for_transcript(hc, rid))["status"] == "failed"
    calls.clear()
    _fake_local_model(monkeypatch, lambda d, s: calls.append(d) or "again")
    await hc.post(f"/recordings/{rid}/transcript", headers=H(hc), json={"language": "auto"})
    await _wait_for_transcript(hc, rid)
    assert calls == [b"a" * 100, b"b" * 100]  # a different language: part 1 is not reused
