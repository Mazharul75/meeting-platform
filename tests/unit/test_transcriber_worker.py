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
        return [
            SimpleNamespace(start=0.0, end=1.5, text=" আমরা "),
            SimpleNamespace(start=1.5, end=2.25, text="start "),
        ], None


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
    resp = _submit(client)
    assert resp.status_code == 202 and resp.json()["status"] == "queued"
    assert _wait(client, resp.json()["id"]) == {
        "status": "done",
        "text": "আমরা start",
        "segments": [{"start": 0.0, "end": 1.5, "text": "আমরা"}, {"start": 1.5, "end": 2.25, "text": "start"}],
        "error": "",
    }


def test_uses_bangla_batched_decoding_and_no_prompt_by_default(client):
    _wait(client, _submit(client).json()["id"])
    assert FakeModel.kwargs["language"] == "bn"
    assert FakeModel.kwargs["initial_prompt"] is None
    assert FakeModel.kwargs["batch_size"] == 4 and FakeModel.kwargs["beam_size"] == 1


def test_batch_size_zero_falls_back_to_one_chunk_at_a_time(client, monkeypatch):
    monkeypatch.setenv("WHISPER_BATCH_SIZE", "0")
    _wait(client, _submit(client).json()["id"])
    assert "batch_size" not in FakeModel.kwargs and FakeModel.kwargs["vad_filter"] is True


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
