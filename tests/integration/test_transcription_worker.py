"""The transcription worker reports its current tunnel address; transcripts then use it."""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy import select

from app import clock
from app.config import Settings
from app.models import AppSetting, AuditLog
from app.services import worker_registry

URL = "/api/transcription-worker/register"
TOKEN = "worker-token-" + "z" * 40  # noqa: S105


def _configure(monkeypatch, token=TOKEN, env_url=""):
    settings = Settings(app_env="test", transcription_worker_token=token, transcription_worker_url=env_url)
    monkeypatch.setattr(worker_registry, "get_settings", lambda: settings)


def _auth(token=TOKEN):
    return {"Authorization": f"Bearer {token}"}


async def test_worker_can_register_its_address_without_a_browser_session(client, session, monkeypatch):
    _configure(monkeypatch)
    r = await client.post(URL, json={"url": "https://abc-def.trycloudflare.com"}, headers=_auth())
    assert r.status_code == 200, r.text  # no CSRF token or cookie needed: the bearer token is the auth
    row = await session.get(AppSetting, worker_registry.URL_KEY)
    assert row.value == "https://abc-def.trycloudflare.com"
    logs = (await session.execute(select(AuditLog).where(AuditLog.action == "transcription.worker_registered"))).scalars()
    assert [entry.details for entry in logs] == [{"worker_host": "abc-def.trycloudflare.com"}]

    await client.post(URL, json={"url": "https://abc-def.trycloudflare.com/"}, headers=_auth())
    actions = [a for (a,) in (await session.execute(select(AuditLog.action))).all()]
    assert actions.count("transcription.worker_registered") == 1  # unchanged address: not logged again


async def test_wrong_or_missing_token_is_refused(client, session, monkeypatch):
    _configure(monkeypatch)
    for headers in (_auth("wrong"), {}):
        r = await client.post(URL, json={"url": "https://evil.trycloudflare.com"}, headers=headers)
        assert r.status_code == 401
    assert await session.get(AppSetting, worker_registry.URL_KEY) is None


async def test_refused_when_no_token_is_configured(client, monkeypatch):
    _configure(monkeypatch, token="")
    r = await client.post(URL, json={"url": "https://abc.trycloudflare.com"}, headers=_auth(""))
    assert r.status_code == 401


async def test_only_a_tunnel_https_origin_is_accepted(client, monkeypatch):
    # Recording audio and the worker token are sent to this address, so nothing else may get in.
    _configure(monkeypatch)
    for bad in (
        "http://abc.trycloudflare.com",
        "https://abc.trycloudflare.com/jobs",
        "https://abc.trycloudflare.com?x=1",
        "https://user:pw@abc.trycloudflare.com",
        "https://abc.trycloudflare.com:8443",
        "https://evil.example.com",
        "https://trycloudflare.com.evil.example",
        "https://127.0.0.1",
        "https://169.254.169.254",
        "https://[::1]",
        "https://localhost",
        "file:///etc/passwd",
        "https://" + "a" * 300 + ".trycloudflare.com",
    ):
        r = await client.post(URL, json={"url": bad}, headers=_auth())
        assert r.status_code in (400, 422), bad


async def test_registered_address_wins_over_the_environment_until_it_goes_stale(session, monkeypatch):
    _configure(monkeypatch, env_url="https://from-env.trycloudflare.com")
    assert await worker_registry.current_url(session) == "https://from-env.trycloudflare.com"
    await worker_registry.save_url(session, "https://registered.trycloudflare.com/")
    await session.commit()
    assert await worker_registry.current_url(session) == "https://registered.trycloudflare.com"

    later = clock.utcnow() + timedelta(hours=8)  # the worker stopped refreshing it
    clock.set_clock(lambda: later)
    assert await worker_registry.current_url(session) == "https://from-env.trycloudflare.com"


async def test_no_token_means_no_worker_even_with_an_address(session, monkeypatch):
    _configure(monkeypatch)
    await worker_registry.save_url(session, "https://registered.trycloudflare.com")
    await session.commit()
    _configure(monkeypatch, token="")  # the owner switched the worker off
    assert await worker_registry.current_url(session) == ""


async def test_invalid_environment_address_is_ignored(session, monkeypatch):
    _configure(monkeypatch, env_url="http://insecure.example")
    assert await worker_registry.current_url(session) == ""


async def test_transcript_job_sends_parts_to_the_registered_worker(
    login_as, make_user, make_meeting, session, storage, monkeypatch, client
):
    from app.services import transcription
    from tests.integration.test_recordings import H, _recording_with_two_parts, _wait_for_transcript

    _configure(monkeypatch)
    await client.post(URL, json={"url": "https://live.trycloudflare.com"}, headers=_auth())
    seen = []

    async def healthy(url):
        seen.append(("health", url))

    async def fake_part(data, suffix, worker_url="", key="", language="auto", vocabulary=None):
        seen.append(("part", worker_url))
        return transcription.PartText("text")

    monkeypatch.setattr(transcription, "check_worker", healthy)
    monkeypatch.setattr(transcription, "transcribe_part", fake_part)
    rid, hc, *_ = await _recording_with_two_parts(login_as, make_user, make_meeting, session, storage)
    await hc.post(f"/recordings/{rid}/transcript", headers=H(hc))
    assert (await _wait_for_transcript(hc, rid))["status"] == "ready"
    assert seen == [("health", "https://live.trycloudflare.com")] + [("part", "https://live.trycloudflare.com")] * 2
