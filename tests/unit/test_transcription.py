"""The transcription client. The real model is never loaded and no real network is used: the
built-in model call and the HTTP transport to the worker are replaced."""
from __future__ import annotations

import os
from types import SimpleNamespace

import httpx
import pytest

from app.config import Settings
from app.services import transcription

WORKER = "https://worker.trycloudflare.com/"


def test_transcribe_local_joins_segment_text(monkeypatch):
    seen_paths = []

    class FakeModel:
        def transcribe(self, path, beam_size, vad_filter):
            seen_paths.append(path)
            segments = [SimpleNamespace(start=0, text=" Hello there. "), SimpleNamespace(start=2.5, text="How are you? ")]
            return segments, SimpleNamespace(language="en")

    monkeypatch.setattr(transcription, "_model", lambda: FakeModel())
    part = transcription._transcribe_local(b"fake webm bytes", ".webm")
    assert part.text == "Hello there. How are you?"
    assert part.segments == [{"start": 0.0, "text": "Hello there."}, {"start": 2.5, "text": "How are you?"}]
    assert seen_paths and seen_paths[0].endswith(".webm")
    assert not os.path.exists(seen_paths[0])  # the temp file is always cleaned up


def test_transcribe_local_handles_no_speech(monkeypatch):
    class FakeModel:
        def transcribe(self, path, beam_size, vad_filter):
            return [], SimpleNamespace(language="en")

    monkeypatch.setattr(transcription, "_model", lambda: FakeModel())
    assert transcription._transcribe_local(b"silence", ".mp4").text == ""


async def test_no_worker_address_uses_the_built_in_model(monkeypatch):
    monkeypatch.setattr(transcription, "_transcribe_local", lambda data, suffix: transcription.PartText("local text"))
    assert (await transcription.transcribe_part(b"x", ".webm")).text == "local text"


@pytest.fixture
def fake_clock(monkeypatch):
    """Waiting advances a fake clock instantly, so retry and timeout rules can be tested."""
    now = [0.0]

    async def sleep(seconds):
        now[0] += seconds

    monkeypatch.setattr(transcription, "_sleep", sleep)
    monkeypatch.setattr(transcription.time, "monotonic", lambda: now[0])
    return now


def _use_worker(monkeypatch, replies, timeout=1800):
    """The worker answers with `replies` in order (httpx.Response or exception); calls are recorded."""
    settings = Settings(app_env="test", transcription_worker_token="tok", transcription_timeout_seconds=timeout)
    monkeypatch.setattr(transcription, "get_settings", lambda: settings)
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        reply = replies.pop(0) if replies else httpx.Response(530)
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(transcription, "_transport", httpx.MockTransport(handler))
    return calls


async def test_part_is_uploaded_as_a_job_then_polled_until_done(monkeypatch, fake_clock):
    calls = _use_worker(monkeypatch, [
        httpx.Response(202, json={"id": "job1", "status": "queued"}),
        httpx.Response(200, json={"status": "running", "text": ""}),
        httpx.Response(200, json={
            "status": "done",
            "text": " আমরা meeting শুরু করছি ",
            "segments": [{"start": 0.4, "end": 2.0, "text": "আমরা meeting শুরু করছি"}],
        }),
    ])
    part = await transcription.transcribe_part(b"x", ".webm", WORKER, key="part-1")
    assert part.text == "আমরা meeting শুরু করছি"
    assert part.segments == [{"start": 0.4, "text": "আমরা meeting শুরু করছি"}]
    upload = calls[0]
    assert (upload.method, str(upload.url)) == ("POST", "https://worker.trycloudflare.com/jobs")
    assert upload.headers["Authorization"] == "Bearer tok"
    assert upload.headers["Idempotency-Key"] == "part-1"  # a retried upload never queues twice
    assert b'filename="part.webm"' in upload.content
    assert [(c.method, str(c.url)) for c in calls[1:]] == [("GET", "https://worker.trycloudflare.com/jobs/job1")] * 2


async def test_waits_while_the_worker_or_its_tunnel_is_briefly_unreachable(monkeypatch, fake_clock):
    _use_worker(monkeypatch, [
        httpx.Response(530),  # Cloudflare: tunnel offline
        httpx.ConnectError("down"),
        httpx.Response(202, json={"id": "j"}),
        httpx.Response(524),  # Cloudflare: a status check timed out
        httpx.Response(200, json={"status": "done", "text": "ok"}),
    ])
    assert (await transcription.transcribe_part(b"x", ".mp4", WORKER)).text == "ok"


async def test_a_worker_that_forgot_the_job_gets_the_part_once_more(monkeypatch, fake_clock):
    calls = _use_worker(monkeypatch, [
        httpx.Response(202, json={"id": "old"}),
        httpx.Response(404),  # the worker restarted and lost its queue
        httpx.Response(202, json={"id": "new"}),
        httpx.Response(200, json={"status": "done", "text": "again"}),
    ])
    assert (await transcription.transcribe_part(b"x", ".webm", WORKER)).text == "again"
    assert [c.method for c in calls] == ["POST", "GET", "POST", "GET"]


async def test_refusal_is_not_retried(monkeypatch, fake_clock):
    calls = _use_worker(monkeypatch, [httpx.Response(401)])
    with pytest.raises(transcription.TranscriptionError):
        await transcription.transcribe_part(b"x", ".webm", WORKER)
    assert len(calls) == 1


async def test_failed_job_raises(monkeypatch, fake_clock):
    _use_worker(monkeypatch, [httpx.Response(202, json={"id": "j"}), httpx.Response(200, json={"status": "failed"})])
    with pytest.raises(transcription.TranscriptionError):
        await transcription.transcribe_part(b"x", ".webm", WORKER)


async def test_gives_up_after_the_timeout(monkeypatch, fake_clock):
    queued = [httpx.Response(200, json={"status": "queued"}) for _ in range(50)]
    _use_worker(monkeypatch, [httpx.Response(202, json={"id": "j"}), *queued], timeout=60)
    with pytest.raises(transcription.TranscriptionError, match="timed out"):
        await transcription.transcribe_part(b"x", ".webm", WORKER)


async def test_switched_off_worker_fails_after_a_few_minutes_not_an_hour(monkeypatch, fake_clock):
    _use_worker(monkeypatch, [])  # every request: 530, tunnel offline
    with pytest.raises(transcription.WorkerOffline) as info:
        await transcription.transcribe_part(b"x", ".webm", WORKER)
    assert fake_clock[0] <= 300
    assert "offline" in info.value.user_message


async def test_returned_text_is_capped(monkeypatch, fake_clock):
    _use_worker(monkeypatch, [
        httpx.Response(202, json={"id": "j"}),
        httpx.Response(200, json={"status": "done", "text": "x" * 500_000}),
    ])
    assert len((await transcription.transcribe_part(b"x", ".webm", WORKER)).text) == transcription.MAX_PART_TEXT


async def test_health_check_passes_or_reports_offline_quickly(monkeypatch, fake_clock):
    _use_worker(monkeypatch, [httpx.Response(200, json={"status": "ok"})])
    await transcription.check_worker(WORKER)
    _use_worker(monkeypatch, [])
    with pytest.raises(transcription.WorkerOffline):
        await transcription.check_worker(WORKER)
    assert fake_clock[0] <= 30


async def test_worker_out_of_memory_gets_a_specific_message(monkeypatch, fake_clock):
    _use_worker(monkeypatch, [
        httpx.Response(202, json={"id": "j"}),
        httpx.Response(200, json={"status": "failed", "text": "", "error": "out_of_memory"}),
    ])
    with pytest.raises(transcription.TranscriptionError) as info:
        await transcription.transcribe_part(b"x", ".webm", WORKER)
    assert info.value.user_message == transcription.OUT_OF_MEMORY_MESSAGE


def test_worker_segments_are_checked_before_they_are_kept():
    raw = [
        {"start": 1.234, "text": " ok "},
        {"start": -1, "text": "negative time"},
        {"start": float("nan"), "text": "not a number"},
        {"start": "3", "text": "string time"},
        {"start": 4, "text": ""},
        {"start": 5, "text": 7},
        "not a dict",
    ]
    assert transcription.clean_segments(raw) == [{"start": 1.23, "text": "ok"}]
    assert transcription.clean_segments("nonsense") == []
    assert len(transcription.clean_segments([{"start": 1, "text": "x"}] * 10_000)) == transcription.MAX_SEGMENTS
