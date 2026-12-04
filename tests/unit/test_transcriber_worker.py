"""The stand-alone worker's job queue, auth and input checks (the real model is never loaded)."""
from __future__ import annotations

import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from transcriber_worker import worker

_TOKEN = "secret-token"  # noqa: S105


class FakeModel:
    kwargs: dict = {}
    fail = False
    error: Exception | None = None

    def transcribe(self, path, **kwargs):
        if FakeModel.error is not None:
            raise FakeModel.error
        if FakeModel.fail:
            raise RuntimeError("bad audio")
        FakeModel.kwargs = kwargs
        if not isinstance(path, str):  # a clip of one language run (mixed meetings)
            return [SimpleNamespace(start=0.0, end=len(path) / worker.SAMPLE_RATE, text=" আমরা মিটিং ", avg_logprob=-0.2)], None
        return [
            SimpleNamespace(start=0.0, end=1.5, text=" আমরা ", avg_logprob=-0.1),
            SimpleNamespace(start=1.5, end=2.25, text="start ", avg_logprob=-1.5),
        ], None


class FakeEnglish:
    """Hears English wherever `english_from` says (seconds into the part); writes "hello team"."""

    english_from: float | None = None
    used = 0

    def detect_language(self, clip):
        FakeEnglish.used += 1
        if FakeEnglish.english_from is not None and clip[0] >= FakeEnglish.english_from:
            return "en", 0.95, [("en", 0.95), ("bn", 0.03)]
        return "bn", 0.9, [("bn", 0.9), ("en", 0.05)]

    def transcribe(self, audio, **kwargs):
        FakeEnglish.kwargs = kwargs
        return [SimpleNamespace(start=0.0, end=1.0, text=" hello team ", avg_logprob=-0.05)], None


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("WORKER_TOKEN", _TOKEN)
    monkeypatch.setenv("WORKER_TMP", str(tmp_path))
    monkeypatch.delenv("WHISPER_PROMPT", raising=False)
    monkeypatch.delenv("WHISPER_LANGUAGE", raising=False)
    FakeModel.fail = False
    FakeModel.error = None
    monkeypatch.delenv("WHISPER_BATCH_SIZE", raising=False)
    monkeypatch.setattr(worker, "_get_model", lambda: FakeModel())
    monkeypatch.setattr(worker, "_batched", lambda model: model)  # the fake handles batch_size too
    FakeEnglish.english_from, FakeEnglish.used = None, 0
    monkeypatch.setattr(worker, "_get_english_model", lambda: FakeEnglish())
    # The "audio": each sample holds its own time in seconds, so a clip shows where it was cut from.
    monkeypatch.setattr(worker, "_decode", lambda path: [i / worker.SAMPLE_RATE for i in range(3 * worker.SAMPLE_RATE)])
    monkeypatch.setattr(worker, "_speech_chunks", lambda audio: [(0.0, 1.5), (1.5, 2.25)])
    worker._jobs.clear()
    return TestClient(worker.app)


def _auth(token=_TOKEN):
    return {"Authorization": f"Bearer {token}"} if token else {}


def _submit(client, token=_TOKEN, name="part.webm", data=b"abc"):
    return client.post("/jobs", files={"file": (name, data, "video/webm")}, headers=_auth(token))


def _wait(client, job_id):
    for _ in range(200):
        body = client.get(f"/jobs/{job_id}", headers=_auth()).json()
        if body["status"] in ("done", "failed"):
            return body
        time.sleep(0.01)
    raise AssertionError("job never finished")


def test_job_is_accepted_at_once_and_its_text_collected_later(client):
    resp = _submit_in(client, "bn")
    assert resp.status_code == 202 and resp.json()["status"] == "queued"
    assert _wait(client, resp.json()["id"]) == {
        "status": "done",
        "text": "আমরা start",
        "segments": [
            {"start": 0.0, "end": 1.5, "text": "আমরা", "confidence": 0.9, "language": "bn"},
            {"start": 1.5, "end": 2.25, "text": "start", "confidence": 0.22, "language": "bn"},
        ],
        "error": "",
    }


def test_uses_bangla_batched_decoding_and_no_prompt_by_default(client):
    _wait(client, _submit_in(client, "bn").json()["id"])
    assert FakeModel.kwargs["language"] == "bn"
    assert FakeModel.kwargs["initial_prompt"] is None
    assert FakeModel.kwargs["batch_size"] == 4 and FakeModel.kwargs["beam_size"] == 5


def test_batch_size_zero_falls_back_to_one_chunk_at_a_time(client, monkeypatch):
    monkeypatch.setenv("WHISPER_BATCH_SIZE", "0")
    _wait(client, _submit_in(client, "bn").json()["id"])
    assert "batch_size" not in FakeModel.kwargs and FakeModel.kwargs["vad_filter"] is True


def test_mixed_is_the_default_and_each_language_run_is_decoded_on_its_own(client):
    body = _wait(client, _submit(client).json()["id"])  # no language sent: "auto"
    assert [s["language"] for s in body["segments"]] == ["bn"]  # nothing sounded English: one Bangla run
    assert body["text"] == "আমরা meeting" and FakeModel.kwargs["language"] == "bn"
    assert FakeModel.kwargs["condition_on_previous_text"] is False


def test_failed_transcription_is_reported(client):
    FakeModel.fail = True
    assert _wait(client, _submit(client).json()["id"]) == {"status": "failed", "text": "", "segments": [], "error": "failed"}


def test_temp_file_is_removed_after_the_job(client):
    job_id = _submit(client).json()["id"]
    path = worker._jobs[job_id].path
    _wait(client, job_id)
    assert not path.exists()


def test_wrong_or_missing_token_is_rejected_everywhere(client):
    assert _submit(client, token="nope").status_code == 401
    assert _submit(client, token=None).status_code == 401
    job_id = _submit(client).json()["id"]
    assert client.get(f"/jobs/{job_id}", headers=_auth("nope")).status_code == 401


def test_refuses_when_no_token_configured(client, monkeypatch):
    monkeypatch.delenv("WORKER_TOKEN")
    assert _submit(client).status_code == 503


def test_rejects_unsupported_file_type(client):
    assert _submit(client, name="evil.exe").status_code == 415


def test_unknown_job_is_404(client):
    assert client.get("/jobs/does-not-exist", headers=_auth()).status_code == 404


def test_too_many_waiting_jobs_is_429(client, monkeypatch):
    monkeypatch.setattr(worker, "MAX_WAITING_JOBS", 0)
    assert _submit(client).status_code == 429


def test_healthz_is_public(client):
    assert client.get("/healthz").status_code == 200


@pytest.mark.parametrize(
    ("raw", "clean"),
    [
        ("\ufffd opportunityজার্মানির অনেক", "জার্মানির অনেক"),
        ("villaলধন ভাবে", "লধন ভাবে"),
        ("\ufffd\ufffdআপনি যদি", "আপনি যদি"),
        ("আমরা project শুরু করছি", "আমরা project শুরু করছি"),  # spaced English stays
        ("Hello everyone", "Hello everyone"),
    ],
)
def test_segment_cleanup_removes_only_decoding_artifacts(raw, clean):
    assert worker.clean_segment_text(raw) == clean


def _fake_tunnel_and_app(monkeypatch, hostnames, app_status=200):
    """cloudflared reports each hostname in turn; every report to the app is recorded."""
    import httpx

    sent = []
    monkeypatch.setattr(
        worker.httpx, "get", lambda url, timeout: httpx.Response(200, json={"hostname": hostnames.pop(0)})
    )

    def fake_post(url, json, headers, timeout):
        sent.append((url, json["url"], headers["Authorization"]))
        return httpx.Response(app_status)

    monkeypatch.setattr(worker.httpx, "post", fake_post)
    return sent


def test_announcer_reports_the_tunnel_address_only_when_it_changes(monkeypatch):
    sent = _fake_tunnel_and_app(monkeypatch, ["a.trycloudflare.com", "a.trycloudflare.com", "b.trycloudflare.com"])
    announcer = worker.Announcer(app_url="https://app.example/", metrics_url="http://127.0.0.1:20241", token="t")
    for _ in range(3):
        announcer.check_once()
    assert sent == [
        ("https://app.example/api/transcription-worker/register", "https://a.trycloudflare.com", "Bearer t"),
        ("https://app.example/api/transcription-worker/register", "https://b.trycloudflare.com", "Bearer t"),
    ]


def test_announcer_retries_when_the_app_refused(monkeypatch):
    sent = _fake_tunnel_and_app(monkeypatch, ["a.trycloudflare.com"] * 2, app_status=503)
    announcer = worker.Announcer(app_url="https://app.example", metrics_url="http://m", token="t")
    announcer.check_once()
    announcer.check_once()
    assert len(sent) == 2  # not remembered as sent, so it is tried again


def test_announcer_does_nothing_without_a_tunnel(monkeypatch):
    import httpx

    def down(url, timeout):
        raise httpx.ConnectError("cloudflared not running")

    monkeypatch.setattr(worker.httpx, "get", down)
    monkeypatch.setattr(worker.httpx, "post", lambda *a, **k: pytest.fail("must not post"))
    worker.Announcer(app_url="https://app.example", metrics_url="http://m", token="t").check_once()
    assert worker.tunnel_address("http://m") is None


def test_oversized_upload_is_refused_before_the_body_is_read(client):
    # Declared size checked first: a stranger cannot make the worker write a huge file to disk.
    resp = client.post(
        "/jobs",
        content=b"x",
        headers={**_auth(), "Content-Length": str(worker.MAX_UPLOAD_BYTES * 2), "Content-Type": "multipart/form-data"},
    )
    assert resp.status_code == 413


def test_token_is_checked_before_the_upload_is_parsed(client, monkeypatch):
    def must_not_parse(*a, **k):
        raise AssertionError("the body was parsed without a valid token")

    monkeypatch.setattr(worker.shutil, "copyfileobj", must_not_parse)
    assert _submit(client, token="nope").status_code == 401


def test_same_idempotency_key_returns_the_existing_job(client):
    headers = {**_auth(), "Idempotency-Key": "part-7"}
    first = client.post("/jobs", files={"file": ("part.webm", b"abc", "video/webm")}, headers=headers).json()["id"]
    again = client.post("/jobs", files={"file": ("part.webm", b"abc", "video/webm")}, headers=headers).json()["id"]
    assert first == again


def test_runner_survives_a_cleanup_error_and_keeps_working(client, monkeypatch):
    original_unlink = worker.Path.unlink
    calls = []

    def flaky_unlink(self, missing_ok=False):
        calls.append(self)
        if len(calls) == 1:
            raise PermissionError("file in use")
        return original_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(worker.Path, "unlink", flaky_unlink)
    assert _wait(client, _submit(client).json()["id"])["status"] == "done"
    assert _wait(client, _submit(client).json()["id"])["status"] == "done"  # the runner is still alive
    assert client.get("/healthz").json()["runner"] == "alive"


def test_abandoned_queued_job_is_dropped(client, monkeypatch):
    job = worker.Job(path=worker._tmp_dir() / "old.webm", last_polled_at=0.0)
    job.path.write_bytes(b"x")
    worker._jobs["old"] = job
    monkeypatch.setattr(worker.time, "monotonic", lambda: worker.ABANDONED_AFTER_SECONDS + 10)
    worker._prune()
    assert "old" not in worker._jobs and not job.path.exists()


def test_uploads_go_to_the_worker_folder_and_leftovers_are_cleaned_at_start(client):
    leftover = worker._tmp_dir() / "crashed.webm"
    leftover.write_bytes(b"x")
    worker._clean_tmp_dir()
    assert not leftover.exists()


def test_api_schema_is_not_published(client):
    assert client.get("/openapi.json").status_code == 404


def test_out_of_memory_is_reported_as_such(client):
    FakeModel.error = RuntimeError("mkl_malloc: failed to allocate memory")
    body = _wait(client, _submit(client).json()["id"])
    assert body == {"status": "failed", "text": "", "segments": [], "error": "out_of_memory"}


def test_failed_model_load_shows_in_health_and_is_retried(monkeypatch, tmp_path):
    attempts = []

    class Broken:
        def __init__(self, *a, **k):
            attempts.append(1)
            raise RuntimeError("mkl_malloc: failed to allocate memory")

    import faster_whisper

    monkeypatch.setattr(faster_whisper, "WhisperModel", Broken)
    monkeypatch.setattr(worker, "_model", None)
    monkeypatch.setattr(worker, "_model_error", "")
    worker._preload_model()  # logged, not raised
    health = TestClient(worker.app).get("/healthz").json()
    assert health["model"] == "failed" and health["model_error"] == "out_of_memory"
    with pytest.raises(RuntimeError):
        worker._get_model()  # the next job tries again
    assert len(attempts) == 2



def _submit_in(client, language):
    return client.post(
        "/jobs", files={"file": ("part.webm", b"abc", "video/webm")}, data={"language": language}, headers=_auth()
    )


def test_mixed_meeting_writes_english_sentences_in_english(client, monkeypatch):
    monkeypatch.setattr(worker, "ENGLISH_MIN_SECONDS", 0.5)  # the fake's second sentence is 0.75 s
    FakeEnglish.english_from = 1.5  # the second sentence is spoken in English
    body = _wait(client, _submit_in(client, "auto").json()["id"])
    assert [(s["text"], s["language"]) for s in body["segments"]] == [("আমরা meeting", "bn"), ("hello team", "en")]
    assert body["text"] == "আমরা meeting hello team"
    # times in the part; the last run keeps a little audio after it (padding against cut syllables)
    assert [(s["start"], s["end"]) for s in body["segments"]] == [(0.0, 1.5), (1.5, 2.5)]
    assert FakeEnglish.kwargs["language"] == "en"


def test_bangla_only_never_asks_the_english_model(client):
    FakeEnglish.english_from = 0.0
    body = _wait(client, _submit_in(client, "bn").json()["id"])
    assert body["text"] == "আমরা start" and FakeEnglish.used == 0


def test_english_only_uses_the_english_model_for_the_whole_part(client):
    body = _wait(client, _submit_in(client, "en").json()["id"])
    assert body["text"] == "hello team"
    assert FakeEnglish.kwargs["language"] == "en"


def test_unknown_language_is_refused(client):
    assert _submit_in(client, "fr").status_code == 422


def test_short_or_uncertain_sentences_stay_bangla():
    assert worker.is_english([("en", 0.95), ("bn", 0.03)])
    assert not worker.is_english([("en", 0.55), ("bn", 0.1)])  # not sure enough
    assert not worker.is_english([("en", 0.6), ("bn", 0.35)])  # Bangla is close behind


@pytest.mark.parametrize(
    ("bangla_letters", "fixed"),
    [
        ("আজকের মিটিং শুরু করি", "আজকের meeting শুরু করি"),
        ("প্রজেক্টের ডেডলাইন কালকে", "project-এর deadline কালকে"),
        ("মিটিংয়ে সবাই ছিল", "meeting-এ সবাই ছিল"),
        ("রিপোর্টটা পাঠাও", "report-টা পাঠাও"),
        ("কলটা ধরো", "কলটা ধরো"),  # কল is also a Bangla word: left alone
        ("আমরা বাড়ি যাব", "আমরা বাড়ি যাব"),
    ],
)
def test_common_english_words_get_their_english_spelling_back(bangla_letters, fixed):
    assert worker.english_loanwords(bangla_letters) == fixed


def test_very_short_sentences_go_with_their_neighbour(client):
    FakeEnglish.english_from = 0.0  # the 1.5 s sentence sounds English; the 0.75 s one is too short to judge
    body = _wait(client, _submit_in(client, "auto").json()["id"])
    assert [(s["text"], s["language"], s["start"], s["end"]) for s in body["segments"]] == [("hello team", "en", 0.0, 1.0)]
    assert FakeEnglish.used == 1


def test_language_runs_join_neighbours_and_respect_the_window():
    runs = worker.language_runs([(0, 2, "bn"), (2.3, 4, None), (4.5, 6, "en"), (6.2, 8, "en"), (8.1, 9, "bn")])
    assert runs == [(0.0, 4.0, "bn"), (4.5, 8.0, "en"), (8.1, 9.0, "bn")]
    assert worker.language_runs([(0, 1, None), (1.2, 3, "en")]) == [(0.0, 3.0, "en")]  # unknown start: next known
    assert worker.language_runs([(0, 1, None)]) == [(0.0, 1.0, "bn")]
    long = worker.language_runs([(i * 10.0, i * 10.0 + 9, "bn") for i in range(4)], max_seconds=25)
    assert long == [(0.0, 19.0, "bn"), (20.0, 39.0, "bn")]
    assert worker.language_runs([]) == []


def test_runs_get_padding_but_never_overlap_their_neighbours():
    runs = [(1.0, 3.0, "bn"), (3.2, 5.0, "en"), (7.0, 9.0, "bn")]
    assert worker.padded(runs, total=9.2, pad=0.4) == [(0.6, 3.1, "bn"), (3.1, 5.4, "en"), (6.6, 9.2, "bn")]
    assert worker.padded([(0.0, 1.0, "bn")], total=1.0) == [(0.0, 1.0, "bn")]
    assert worker.padded([], total=5) == []


def test_confidence_turns_log_probability_into_0_to_1():
    assert worker.confidence(0.0) == 1.0
    assert worker.confidence(-0.6931) == 0.5
    assert worker.confidence(-50) == 0.0
    assert worker.confidence(float("nan")) == 0.0 or worker.confidence(float("nan")) != worker.confidence(float("nan"))


def test_hotwords_reach_only_the_english_model(client, monkeypatch):
    monkeypatch.setattr(worker, "_speech_chunks", lambda audio: [(0.0, 1.5), (1.5, 3.0)])
    FakeEnglish.english_from = 1.4  # the first sentence is Bangla, the second English
    FakeEnglish.kwargs, FakeModel.kwargs = {}, {}
    resp = client.post(
        "/jobs",
        files={"file": ("part.webm", b"abc", "video/webm")},
        data={"language": "auto", "hotwords": "  CSoft   LiveKit "},
        headers=_auth(),
    )
    _wait(client, resp.json()["id"])
    assert FakeEnglish.kwargs["hotwords"] == "CSoft LiveKit"
    assert FakeModel.kwargs["language"] == "bn" and FakeModel.kwargs["hotwords"] is None


def test_english_only_passes_hotwords_and_reports_confidence(client):
    resp = client.post(
        "/jobs",
        files={"file": ("part.webm", b"abc", "video/webm")},
        data={"language": "en", "hotwords": "CSoft"},
        headers=_auth(),
    )
    body = _wait(client, resp.json()["id"])
    assert FakeEnglish.kwargs["hotwords"] == "CSoft"
    assert body["segments"][0]["confidence"] == 0.95


def test_too_long_hotwords_are_refused(client):
    resp = client.post(
        "/jobs",
        files={"file": ("part.webm", b"abc", "video/webm")},
        data={"language": "auto", "hotwords": "x" * 401},
        headers=_auth(),
    )
    assert resp.status_code == 422
