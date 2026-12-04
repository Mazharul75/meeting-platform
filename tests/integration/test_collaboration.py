"""Agenda, shared notes, polls, attendance, meeting lock, guest waiting room and removing someone."""
from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.config import get_settings
from app.models import AgendaItem, Attendance, AuditLog, GuestAdmission
from tests.conftest import csrf_of


def H(c):
    return {"X-CSRF-Token": c.csrf, "Accept": "application/json"}


def _livekit(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "livekit_url", "wss://fake.livekit.cloud")
    monkeypatch.setattr(s, "livekit_api_key", "test-key")
    monkeypatch.setattr(s, "livekit_api_secret", "test-secret-" + "x" * 20)


# ---------------------------------------------------------------------------------- agenda


async def test_host_builds_the_agenda_and_invited_people_can_read_it(login_as, make_user, make_meeting, session):
    host, ivy, other = await make_user("h@x.com"), await make_user("i@x.com"), await make_user("o@x.com")
    m = await make_meeting(host, [ivy])
    hc, ic, oc = await login_as(host), await login_as(ivy), await login_as(other)
    for title in ("Welcome", "Budget  review", ""):
        r = await hc.post(f"/meetings/{m.id}/agenda", data={"csrf_token": hc.csrf, "title": title, "minutes": "15"})
        assert r.status_code == 303
    assert (await ic.post(f"/meetings/{m.id}/agenda", data={"csrf_token": ic.csrf, "title": "x"})).status_code == 403
    data = (await ic.get(f"/api/meetings/{m.id}/agenda")).json()
    assert [i["title"] for i in data["items"]] == ["Welcome", "Budget review"] and data["can_edit"] is False
    assert (await oc.get(f"/api/meetings/{m.id}/agenda")).status_code == 404

    first = data["items"][0]["id"]
    r = await hc.post(f"/api/meetings/{m.id}/agenda/{first}/done", headers=H(hc), json={"done": True})
    assert r.json()["items"][0]["done"] is True
    assert (await ic.post(f"/api/meetings/{m.id}/agenda/{first}/done", headers=H(ic), json={"done": False})).status_code == 403
    page = (await ic.get(f"/meetings/{m.id}")).text
    assert "Agenda" in page and "Budget review" in page

    await hc.post(f"/meetings/{m.id}/agenda/{first}/delete", data={"csrf_token": hc.csrf})
    assert len((await session.execute(select(AgendaItem))).scalars().all()) == 1


async def test_agenda_items_of_another_meeting_cannot_be_touched(login_as, make_user, make_meeting):
    host = await make_user("h@x.com")
    m1, m2 = await make_meeting(host, title="one"), await make_meeting(host, title="two")
    c = await login_as(host)
    await c.post(f"/meetings/{m1.id}/agenda", data={"csrf_token": c.csrf, "title": "Only in one"})
    item = (await c.get(f"/api/meetings/{m1.id}/agenda")).json()["items"][0]["id"]
    assert (await c.post(f"/meetings/{m2.id}/agenda/{item}/delete", data={"csrf_token": c.csrf})).status_code == 404
    assert (await c.post(f"/api/meetings/{m2.id}/agenda/{item}/done", headers=H(c), json={"done": True})).status_code == 404


# ----------------------------------------------------------------------------------- notes


async def test_shared_notes_save_and_refuse_to_overwrite_newer_notes(login_as, make_user, make_meeting):
    host, ivy = await make_user("h@x.com", name="Hana"), await make_user("i@x.com", name="Ivy")
    m = await make_meeting(host, [ivy])
    hc, ic = await login_as(host), await login_as(ivy)
    start = (await ic.get(f"/api/meetings/{m.id}/notes")).json()
    assert start == {"text": "", "version": "", "updated_by": None}

    saved = await hc.put(f"/api/meetings/{m.id}/notes", headers=H(hc), json={"text": "Decisions: ship", "version": ""})
    assert saved.status_code == 200 and saved.json()["updated_by"] == "Hana"
    # Ivy still has the old (empty) version open: her save must not wipe Hana's notes.
    clash = await ic.put(f"/api/meetings/{m.id}/notes", headers=H(ic), json={"text": "mine", "version": ""})
    assert clash.status_code == 409 and clash.json()["text"] == "Decisions: ship"
    ok = await ic.put(f"/api/meetings/{m.id}/notes", headers=H(ic),
                      json={"text": "Decisions: ship\nIvy: follow up", "version": clash.json()["version"]})
    assert ok.status_code == 200 and ok.json()["updated_by"] == "Ivy"


async def test_notes_need_access_and_have_a_size_limit(login_as, make_user, make_meeting):
    host, other = await make_user("h@x.com"), await make_user("o@x.com")
    m = await make_meeting(host)
    oc, hc = await login_as(other), await login_as(host)
    assert (await oc.get(f"/api/meetings/{m.id}/notes")).status_code == 404
    assert (await oc.put(f"/api/meetings/{m.id}/notes", headers=H(oc), json={"text": "x"})).status_code == 404
    big = await hc.put(f"/api/meetings/{m.id}/notes", headers=H(hc), json={"text": "x" * 20001})
    assert big.status_code == 422


# ----------------------------------------------------------------------------------- polls


async def test_poll_create_vote_change_and_close(login_as, make_user, make_meeting):
    host, ivy, ann = await make_user("h@x.com"), await make_user("i@x.com"), await make_user("a@x.com")
    m = await make_meeting(host, [ivy, ann])
    hc, ic, ac = await login_as(host), await login_as(ivy), await login_as(ann)
    r = await hc.post(f"/api/meetings/{m.id}/polls", headers=H(hc),
                      json={"question": "Lunch?", "options": ["Rice", "Noodles", " "]})
    assert r.status_code == 201
    poll = r.json()["polls"][0]
    assert poll["options"] == ["Rice", "Noodles"] and poll["counts"] == [0, 0]  # host always sees counts

    before = (await ic.get(f"/api/meetings/{m.id}/polls")).json()["polls"][0]
    assert before["counts"] is None and before["my_vote"] is None  # no peeking before voting
    vote = await ic.post(f"/api/meetings/{m.id}/polls/{poll['id']}/vote", headers=H(ic), json={"option": 0})
    assert vote.json()["poll"]["counts"] == [1, 0]
    again = await ic.post(f"/api/meetings/{m.id}/polls/{poll['id']}/vote", headers=H(ic), json={"option": 1})
    assert again.json()["poll"]["counts"] == [0, 1] and again.json()["poll"]["my_vote"] == 1
    assert (await ic.post(f"/api/meetings/{m.id}/polls/{poll['id']}/vote", headers=H(ic), json={"option": 5})).status_code == 422

    assert (await ic.post(f"/api/meetings/{m.id}/polls/{poll['id']}/close", headers=H(ic))).status_code == 403
    closed = await hc.post(f"/api/meetings/{m.id}/polls/{poll['id']}/close", headers=H(hc))
    assert closed.json()["poll"]["status"] == "closed"
    late = await ac.post(f"/api/meetings/{m.id}/polls/{poll['id']}/vote", headers=H(ac), json={"option": 0})
    assert late.status_code == 409
    seen = (await ac.get(f"/api/meetings/{m.id}/polls")).json()["polls"][0]
    assert seen["counts"] == [0, 1]  # results are public once closed


async def test_polls_validate_input_and_only_staff_who_may_edit_create_them(login_as, make_user, make_meeting):
    host, ivy = await make_user("h@x.com"), await make_user("i@x.com")
    m = await make_meeting(host, [ivy])
    hc, ic = await login_as(host), await login_as(ivy)
    url = f"/api/meetings/{m.id}/polls"
    for body in ({"question": "", "options": ["a", "b"]}, {"question": "Q", "options": ["a"]},
                 {"question": "Q", "options": ["Yes", "yes"]}, {"question": "Q", "options": [str(i) for i in range(7)]}):
        assert (await hc.post(url, headers=H(hc), json=body)).status_code == 422, body
    assert (await ic.post(url, headers=H(ic), json={"question": "Q", "options": ["a", "b"]})).status_code == 403


# ------------------------------------------------------------------------------ attendance


async def test_attendance_is_recorded_on_join_and_exported_for_the_host(login_as, make_user, make_meeting, monkeypatch, session):
    _livekit(monkeypatch)
    host, ivy = await make_user("h@x.com", name="Hana"), await make_user("i@x.com", name="=cmd|Ivy")
    m = await make_meeting(host, [ivy])
    hc, ic = await login_as(host), await login_as(ivy)
    tok = (await ic.post(f"/api/meetings/{m.id}/livekit-token", headers=H(ic), json={})).json()
    await hc.post(f"/api/meetings/{m.id}/livekit-token", headers=H(hc), json={})
    visit = (await session.execute(select(Attendance).where(Attendance.identity == tok["identity"]))).scalar_one()
    assert visit.user_id == ivy.id and visit.left_at is None

    r = await ic.post(f"/api/meetings/{m.id}/attendance/{tok['identity']}", headers=H(ic), json={"leaving": True})
    assert r.status_code == 200
    # Nobody may ping someone else's visit.
    assert (await hc.post(f"/api/meetings/{m.id}/attendance/{tok['identity']}", headers=H(hc), json={})).status_code == 404

    assert (await ic.get(f"/meetings/{m.id}/attendance.csv")).status_code == 403
    csv = await hc.get(f"/meetings/{m.id}/attendance.csv")
    assert csv.status_code == 200 and csv.headers["content-type"].startswith("text/csv")
    body = csv.content.decode("utf-8-sig")
    assert body.splitlines()[0] == "Name,Type,First joined,Last seen,Minutes,Visits"
    assert "Hana,Staff" in body and "'=cmd|Ivy,Staff" in body  # formula injection neutralised
    page = (await hc.get(f"/meetings/{m.id}")).text
    assert "Attendance" in page and "attendance.csv" in page


# -------------------------------------------------------------------------- lock and remove


async def test_locked_meeting_lets_only_the_host_and_admin_in(login_as, make_user, make_meeting, monkeypatch):
    _livekit(monkeypatch)
    host, ivy, admin = await make_user("h@x.com"), await make_user("i@x.com"), await make_user("a@x.com", "admin")
    m = await make_meeting(host, [ivy])
    hc, ic, ac = await login_as(host), await login_as(ivy), await login_as(admin)
    assert (await ic.post(f"/api/meetings/{m.id}/settings", headers=H(ic), json={"locked": True})).status_code == 403
    r = await hc.post(f"/api/meetings/{m.id}/settings", headers=H(hc), json={"locked": True})
    assert r.json() == {"locked": True, "waiting_room": True}
    blocked = await ic.post(f"/api/meetings/{m.id}/livekit-token", headers=H(ic), json={})
    assert blocked.status_code == 423 and blocked.json()["error"] == "locked"
    for c in (hc, ac):
        assert (await c.post(f"/api/meetings/{m.id}/livekit-token", headers=H(c), json={})).status_code == 200
    await hc.post(f"/api/meetings/{m.id}/settings", headers=H(hc), json={"locked": False})
    assert (await ic.post(f"/api/meetings/{m.id}/livekit-token", headers=H(ic), json={})).status_code == 200


async def test_host_removes_a_participant(login_as, make_user, make_meeting, monkeypatch, session):
    _livekit(monkeypatch)
    calls = []

    async def fake_remove(settings, room, identity):
        calls.append((room, identity))

    from app.routers import livekit as livekit_router

    monkeypatch.setattr(livekit_router.livekit_tokens, "remove_participant", fake_remove)
    host, ivy = await make_user("h@x.com"), await make_user("i@x.com")
    m = await make_meeting(host, [ivy])
    hc, ic = await login_as(host), await login_as(ivy)
    assert (await ic.post(f"/api/meetings/{m.id}/participants/abc123/remove", headers=H(ic))).status_code == 403
    assert (await hc.post(f"/api/meetings/{m.id}/participants/a%20b/remove", headers=H(hc))).status_code == 422
    r = await hc.post(f"/api/meetings/{m.id}/participants/abc123/remove", headers=H(hc))
    assert r.status_code == 200 and calls == [(str(m.room_name), "abc123")]
    assert "livekit.remove" in [a for (a,) in (await session.execute(select(AuditLog.action))).all()]


# ---------------------------------------------------------------------------- waiting room


async def _guest(make_client, hc, m):
    r = await hc.post(f"/meetings/{m.id}/guest-links", data={"csrf_token": hc.csrf})
    token = re.search(r"/join/([\w-]+)", r.text).group(1)
    g = make_client()
    gh = {"X-CSRF-Token": await csrf_of(g, f"/join/{token}"), "Accept": "application/json"}
    return g, gh, token


async def test_guest_waits_until_the_host_admits_them(login_as, make_user, make_meeting, make_client, monkeypatch, session):
    _livekit(monkeypatch)
    host = await make_user("h@x.com")
    m = await make_meeting(host, start=datetime.now(UTC) + timedelta(minutes=5))
    hc = await login_as(host)
    g, gh, token = await _guest(make_client, hc, m)

    # Straight to the token without knocking: refused while the waiting room is on.
    assert (await g.post(f"/join/{token}/livekit-token", headers=gh)).json()["error"] == "waiting"
    knock = (await g.post(f"/join/{token}/knock?name=Cara", headers=gh)).json()
    assert knock["status"] == "waiting" and len(knock["key"]) > 20
    key = {**gh, "X-Admission-Key": knock["key"]}
    assert (await g.post(f"/join/{token}/livekit-token", headers=key)).status_code == 403

    waiting = (await hc.get(f"/api/meetings/{m.id}/waiting")).json()["waiting"]
    assert [w["name"] for w in waiting] == ["Cara"]
    r = await hc.post(f"/api/meetings/{m.id}/waiting/{waiting[0]['id']}", headers=H(hc), json={"admit": True})
    assert r.json() == {"status": "admitted"}
    assert (await g.post(f"/join/{token}/knock", headers=key)).json()["status"] == "admitted"
    joined = await g.post(f"/join/{token}/livekit-token", headers=key)
    assert joined.status_code == 200 and joined.json()["display_name"] == "Cara"

    # The guest's attendance ping works only for their own visit.
    identity = joined.json()["identity"]
    assert (await g.post(f"/join/{token}/attendance/{identity}", headers=gh, json={"leaving": True})).status_code == 200
    assert (await g.post(f"/join/{token}/attendance/notmine123", headers=gh, json={})).status_code == 404
    admission = (await session.execute(select(GuestAdmission))).scalar_one()
    assert admission.identity == identity
    await g.aclose()


async def test_denied_or_removed_guest_cannot_get_a_token(login_as, make_user, make_meeting, make_client, monkeypatch):
    _livekit(monkeypatch)

    async def fake_remove(settings, room, identity):
        return None

    from app.routers import livekit as livekit_router

    monkeypatch.setattr(livekit_router.livekit_tokens, "remove_participant", fake_remove)
    host = await make_user("h@x.com")
    m = await make_meeting(host, start=datetime.now(UTC) + timedelta(minutes=5))
    hc = await login_as(host)
    g, gh, token = await _guest(make_client, hc, m)

    first = (await g.post(f"/join/{token}/knock?name=Dan", headers=gh)).json()
    adm = (await hc.get(f"/api/meetings/{m.id}/waiting")).json()["waiting"][0]["id"]
    await hc.post(f"/api/meetings/{m.id}/waiting/{adm}", headers=H(hc), json={"admit": False})
    key = {**gh, "X-Admission-Key": first["key"]}
    assert (await g.post(f"/join/{token}/knock", headers=key)).json()["status"] == "denied"
    assert (await g.post(f"/join/{token}/livekit-token", headers=key)).json()["error"] == "denied"

    # Admitted, joined, then removed by the host: the same browser key no longer works.
    second = (await g.post(f"/join/{token}/knock?name=Dan", headers=gh)).json()
    adm2 = (await hc.get(f"/api/meetings/{m.id}/waiting")).json()["waiting"][0]["id"]
    await hc.post(f"/api/meetings/{m.id}/waiting/{adm2}", headers=H(hc), json={"admit": True})
    key2 = {**gh, "X-Admission-Key": second["key"]}
    identity = (await g.post(f"/join/{token}/livekit-token", headers=key2)).json()["identity"]
    assert (await hc.post(f"/api/meetings/{m.id}/participants/{identity}/remove", headers=H(hc))).status_code == 200
    assert (await g.post(f"/join/{token}/livekit-token", headers=key2)).status_code == 403
    await g.aclose()


async def test_waiting_room_off_lets_guests_straight_in_and_lock_stops_them(
    login_as, make_user, make_meeting, make_client, monkeypatch
):
    _livekit(monkeypatch)
    host, ivy = await make_user("h@x.com"), await make_user("i@x.com")
    m = await make_meeting(host, [ivy], start=datetime.now(UTC) + timedelta(minutes=5))
    hc, ic = await login_as(host), await login_as(ivy)
    assert (await ic.post(f"/meetings/{m.id}/settings", data={"csrf_token": ic.csrf})).status_code == 403
    r = await hc.post(f"/meetings/{m.id}/settings", data={"csrf_token": hc.csrf})  # unticked box = off
    assert r.status_code == 303
    g, gh, token = await _guest(make_client, hc, m)
    knock = (await g.post(f"/join/{token}/knock?name=Eve", headers=gh)).json()
    assert knock["status"] == "admitted"
    assert (await g.post(f"/join/{token}/livekit-token", headers=gh)).status_code == 200
    await hc.post(f"/api/meetings/{m.id}/settings", headers=H(hc), json={"locked": True})
    assert (await g.post(f"/join/{token}/livekit-token", headers=gh)).status_code == 423
    await g.aclose()


async def test_waiting_list_and_decisions_are_host_only(login_as, make_user, make_meeting):
    host, ivy, other = await make_user("h@x.com"), await make_user("i@x.com"), await make_user("o@x.com")
    m = await make_meeting(host, [ivy])
    ic, oc = await login_as(ivy), await login_as(other)
    assert (await ic.get(f"/api/meetings/{m.id}/waiting")).status_code == 403
    assert (await oc.get(f"/api/meetings/{m.id}/waiting")).status_code == 404
