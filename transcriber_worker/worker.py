"""Stand-alone transcription worker. Runs an open-source Whisper model that is too big for the
web app's host (Render free, 512MB) on a machine with a few GB of free RAM, e.g. a company PC.

Default model: a Bangla fine-tune of Whisper medium (from the Bengali.AI speech recognition
competition, MIT licence). On 25 Bangla test clips (Google FLEURS) it scored 18.8% word errors /
4.5% character errors, against 70% / 31.5% for stock large-v3 and 110% / 97% for "tiny" - and it
needs about half the memory of large-v3.

The web app uploads each recording part to POST /jobs (bearer token) and gets a job id back at
once, then polls GET /jobs/{id} until the text is ready. No request is ever long-running, so the
worker works behind a Cloudflare tunnel, which cuts any single request off after 100 seconds.
Everything is configured with environment variables:

  WORKER_TOKEN      required - shared secret, must equal TRANSCRIPTION_WORKER_TOKEN in the app
  WHISPER_MODEL     CTranslate2 model: Hugging Face id, local folder or a size such as
                    "large-v3" (default DEFAULT_MODEL below)
  WHISPER_LANGUAGE  default "bn"; empty = auto-detect per file
  WHISPER_PROMPT    optional spelling/vocabulary hint; off by default (it hurt accuracy in tests)
  WHISPER_BEAM_SIZE default 1 (greedy): 19.6% vs 18.8% word errors with 5, but ~40% faster
  WHISPER_BATCH_SIZE default 4: batched decoding, ~2.8x faster and slightly more accurate on
                    long parts; 0 = one chunk at a time (uses less memory)
  CPU_THREADS       default 2
  APP_URL           optional - the meeting app (e.g. https://<app>.onrender.com). When set, the
                    worker reports its current tunnel address to the app, so nobody has to update
                    Render by hand after a restart (a free quick tunnel's address changes each time)
  TUNNEL_METRICS_URL  where cloudflared's metrics server listens (default http://127.0.0.1:20241)
  WORKER_TMP        folder for uploaded parts while they wait (default: <system temp>/csoft-worker)
"""
from __future__ import annotations

import hmac
import logging
import os
import queue
import re
import secrets
import shutil
import tempfile
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, File, Header, HTTPException, Request, Response, UploadFile
from fastapi.responses import JSONResponse

MAX_UPLOAD_BYTES = 60 * 1024 * 1024
DEFAULT_MODEL = "IamSanjid/tugstugi_bengaliai-regional-asr_whisper-medium-ct2"
# The app sends one part at a time, so a long queue only ever means abandoned or abusive uploads.
MAX_WAITING_JOBS = 10
JOB_KEEP_SECONDS = 3600  # finished results are kept this long for the app to collect
# A job nobody has asked about for this long was abandoned (the app restarted): it is dropped,
# so it does not hold up the next one.
ABANDONED_AFTER_SECONDS = 600
ANNOUNCE_CHECK_SECONDS = 60  # how often the tunnel address is checked for a change
ANNOUNCE_REFRESH_SECONDS = 6 * 3600  # re-sent now and then even when unchanged, as a safety net
_COPY_CHUNK = 1024 * 1024

log = logging.getLogger("transcriber_worker")


@dataclass
class Job:
    path: Path
    key: str = ""
    status: str = "queued"  # uploading | queued | running | done | failed
    text: str = ""
    segments: list[dict[str, Any]] = field(default_factory=list)  # timed pieces of the text
    error: str = ""  # why it failed: "out_of_memory" or "failed"
    finished_at: float = 0.0
    last_polled_at: float = field(default_factory=time.monotonic)


_model: Any = None
_model_error = ""  # why the last attempt to load the model failed ("" = no failure)
_model_lock = threading.Lock()
_jobs: dict[str, Job] = {}
_jobs_lock = threading.Lock()
_queue: queue.Queue[str] = queue.Queue()
_runner: threading.Thread | None = None


def _tmp_dir() -> Path:
    path = Path(os.environ.get("WORKER_TMP") or Path(tempfile.gettempdir()) / "csoft-worker")
    path.mkdir(parents=True, exist_ok=True)
    return path


def _clean_tmp_dir() -> None:
    """Parts left behind by a crashed or killed worker are never coming back for."""
    for leftover in _tmp_dir().glob("*"):
        if leftover.suffix in (".webm", ".mp4"):
            leftover.unlink(missing_ok=True)


def _get_model() -> Any:
    """Loads the model on first use. A failed load (typically: not enough free memory) is
    remembered for /healthz and tried again by the next job, instead of failing silently."""
    global _model, _model_error
    with _model_lock:
        if _model is None:
            from faster_whisper import WhisperModel

            try:
                _model = WhisperModel(
                    os.environ.get("WHISPER_MODEL", DEFAULT_MODEL),
                    device="cpu",
                    compute_type="int8",
                    cpu_threads=int(os.environ.get("CPU_THREADS", "2")),
                )
            except Exception as exc:
                _model_error = _failure_kind(exc)
                raise
            _model_error = ""
        return _model


def _failure_kind(exc: BaseException) -> str:
    if isinstance(exc, MemoryError) or "allocate memory" in str(exc).lower():
        return "out_of_memory"
    return "failed"


def _preload_model() -> None:
    try:
        _get_model()
    except Exception:
        log.exception("the speech model could not be loaded - it is tried again with the next job")


def _batched(model: Any) -> Any:
    from faster_whisper import BatchedInferencePipeline

    return BatchedInferencePipeline(model=model)


def _transcribe_file(path: Path) -> list[dict[str, Any]]:
    """The part's speech as segments: [{"start": seconds, "end": seconds, "text": ...}]."""
    options: dict[str, Any] = {
        "language": os.environ.get("WHISPER_LANGUAGE", "bn") or None,
        # Off by default: a mixed Bangla/English hint prompt raised the default model's word
        # errors from 18.8% to 50.8% in testing. Only set WHISPER_PROMPT after measuring it.
        "initial_prompt": os.environ.get("WHISPER_PROMPT") or None,
        "beam_size": int(os.environ.get("WHISPER_BEAM_SIZE", "1")),
        "condition_on_previous_text": False,  # stops one bad sentence repeating through the rest
    }
    batch_size = int(os.environ.get("WHISPER_BATCH_SIZE", "4"))
    if batch_size > 0:
        # Batched: splits the part at pauses and decodes several chunks at once. On a 5.9-minute
        # Bangla part: ~200 s instead of an estimated ~565 s, word errors 21.0% instead of 23.5%.
        segments, _info = _batched(_get_model()).transcribe(str(path), batch_size=batch_size, **options)
    else:
        segments, _info = _get_model().transcribe(
            str(path), vad_filter=True, vad_parameters={"min_silence_duration_ms": 500}, **options
        )
    cleaned = ((seg, clean_segment_text(seg.text)) for seg in segments)
    return [{"start": round(seg.start, 2), "end": round(seg.end, 2), "text": text} for seg, text in cleaned if text]


# Artifacts seen at the start of segments in testing (4 of 25 clips with beam 1): a broken
# character from a half-decoded token, and a stray English word glued straight onto the Bangla
# ("opportunityজার্মানির"). Real English is never glued to a Bangla letter without a space - the
# Bangla model writes English speech in Bangla script anyway - so both are safe to remove.
_GLUED_LATIN_START = re.compile(r"^\s*[A-Za-z]+(?=[ঀ-৿])")


def clean_segment_text(text: str) -> str:
    text = text.replace("�", "")
    return _GLUED_LATIN_START.sub("", text).strip()


def _run_one(job_id: str) -> None:
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job is None:
            return
        if time.monotonic() - job.last_polled_at > ABANDONED_AFTER_SECONDS:
            del _jobs[job_id]  # nobody is waiting for it any more
            job.path.unlink(missing_ok=True)
            return
        job.status = "running"
    error = ""
    segments: list[dict[str, Any]] = []
    try:
        segments = _transcribe_file(job.path)
        status = "done"
    except Exception as exc:
        log.exception("transcription job failed")
        status, error = "failed", _failure_kind(exc)
    text = " ".join(seg["text"] for seg in segments).strip()
    with _jobs_lock:
        job.text, job.segments, job.status, job.error = text, segments, status, error
        job.finished_at = time.monotonic()
    try:
        job.path.unlink(missing_ok=True)
    except OSError:  # e.g. Windows: an antivirus scanner still has the file open
        log.warning("could not delete %s", job.path.name)


def _run_jobs() -> None:
    # The single runner thread. Nothing may end it: if it died, every later job would wait forever.
    while True:
        job_id = _queue.get()
        try:
            _run_one(job_id)
        except Exception:
            log.exception("unexpected error in the job runner")


def _ensure_runner() -> None:
    global _runner
    with _jobs_lock:
        if _runner is None or not _runner.is_alive():
            _runner = threading.Thread(target=_run_jobs, daemon=True, name="transcription-runner")
            _runner.start()


def _prune() -> None:
    now = time.monotonic()
    with _jobs_lock:
        for job_id, job in list(_jobs.items()):
            finished_long_ago = bool(job.finished_at) and now - job.finished_at > JOB_KEEP_SECONDS
            abandoned = job.status == "queued" and now - job.last_polled_at > ABANDONED_AFTER_SECONDS
            if finished_long_ago or abandoned:
                del _jobs[job_id]
                job.path.unlink(missing_ok=True)


def tunnel_address(metrics_url: str) -> str | None:
    """The quick tunnel's current public address, as reported by the local cloudflared."""
    try:
        resp = httpx.get(f"{metrics_url.rstrip('/')}/quicktunnel", timeout=5)
        hostname = resp.json().get("hostname") if resp.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        return None
    return f"https://{hostname}" if isinstance(hostname, str) and hostname else None


@dataclass
class Announcer:
    app_url: str
    metrics_url: str
    token: str
    last_url: str | None = None
    last_sent_at: float = 0.0

    def check_once(self) -> None:
        url = tunnel_address(self.metrics_url)
        if url is None:
            return
        if url == self.last_url and time.monotonic() - self.last_sent_at < ANNOUNCE_REFRESH_SECONDS:
            return
        try:
            resp = httpx.post(
                f"{self.app_url.rstrip('/')}/api/transcription-worker/register",
                json={"url": url},
                headers={"Authorization": f"Bearer {self.token}"},
                timeout=90,  # a sleeping Render free instance takes a while to wake up
            )
        except httpx.HTTPError as exc:
            log.warning("could not reach the app to report %s: %s", url, type(exc).__name__)
            return
        if resp.status_code == 200:
            log.info("reported tunnel address %s to the app", url)
            self.last_url, self.last_sent_at = url, time.monotonic()
        else:
            log.warning("the app refused the tunnel address: HTTP %s", resp.status_code)

    def run_forever(self) -> None:
        while True:
            try:
                self.check_once()
            except Exception:
                log.exception("unexpected error while reporting the tunnel address")
            time.sleep(ANNOUNCE_CHECK_SECONDS)


@asynccontextmanager
async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
    _clean_tmp_dir()
    # Load the model in the background at start-up, so the first real job does not pay for it
    # and /healthz answers straight away.
    if os.environ.get("WORKER_PRELOAD", "1") == "1":
        threading.Thread(target=_preload_model, daemon=True).start()
    if os.environ.get("APP_URL") and os.environ.get("WORKER_TOKEN"):
        announcer = Announcer(
            app_url=os.environ["APP_URL"],
            metrics_url=os.environ.get("TUNNEL_METRICS_URL", "http://127.0.0.1:20241"),
            token=os.environ["WORKER_TOKEN"],
        )
        threading.Thread(target=announcer.run_forever, daemon=True).start()
    yield


app = FastAPI(
    title="CSoft transcription worker", docs_url=None, redoc_url=None, openapi_url=None, lifespan=_lifespan
)


def _token_ok(authorization: str | None) -> bool:
    expected = os.environ.get("WORKER_TOKEN", "")
    supplied = (authorization or "").removeprefix("Bearer ").strip()
    return bool(expected) and hmac.compare_digest(supplied.encode(), expected.encode())


@app.middleware("http")
async def _guard(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
    """Checks the token and the declared size BEFORE the body is read: otherwise anyone who
    learns the tunnel address could fill this PC's disk with uploads that are refused later."""
    if request.url.path.startswith("/jobs"):
        if not os.environ.get("WORKER_TOKEN"):
            return JSONResponse({"detail": "worker token not configured"}, status_code=503)
        if not _token_ok(request.headers.get("authorization")):
            return JSONResponse({"detail": "unauthorized"}, status_code=401)
        if request.method == "POST":
            try:
                declared = int(request.headers.get("content-length", ""))
            except ValueError:
                return JSONResponse({"detail": "length required"}, status_code=411)
            if declared > MAX_UPLOAD_BYTES + 64 * 1024:  # a little room for the multipart framing
                return JSONResponse({"detail": "file too large"}, status_code=413)
    return await call_next(request)


@app.get("/healthz")
def healthz() -> dict[str, str]:
    with _jobs_lock:
        waiting = sum(1 for j in _jobs.values() if j.status in ("uploading", "queued", "running"))
    model = "loaded" if _model is not None else ("failed" if _model_error else "loading")
    return {
        "status": "ok",
        "model": model,
        "model_error": _model_error,
        "runner": "alive" if _runner is not None and _runner.is_alive() else "idle",
        "jobs_waiting": str(waiting),
    }


@app.post("/jobs", response_model=None)
def create_job(
    file: UploadFile = File(...), idempotency_key: str = Header(default="", max_length=100)
) -> JSONResponse:
    suffix = Path(file.filename or "part.webm").suffix.lower()
    if suffix not in (".webm", ".mp4"):
        raise HTTPException(status_code=415, detail="unsupported file type")
    _prune()
    with _jobs_lock:
        if idempotency_key:
            for existing_id, existing in _jobs.items():
                if existing.key == idempotency_key and existing.status != "failed":
                    existing.last_polled_at = time.monotonic()
                    return JSONResponse({"id": existing_id, "status": existing.status}, status_code=202)
        if sum(1 for j in _jobs.values() if j.status in ("uploading", "queued", "running")) >= MAX_WAITING_JOBS:
            raise HTTPException(status_code=429, detail="too many jobs waiting")
        job_id = secrets.token_urlsafe(16)
        path = _tmp_dir() / f"{job_id}{suffix}"
        _jobs[job_id] = Job(path=path, key=idempotency_key, status="uploading")
    try:
        with path.open("wb") as out:  # streamed in chunks: never the whole part in memory
            shutil.copyfileobj(file.file, out, _COPY_CHUNK)
        if path.stat().st_size > MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail="file too large")
    except BaseException:
        with _jobs_lock:
            _jobs.pop(job_id, None)
        path.unlink(missing_ok=True)
        raise
    with _jobs_lock:
        _jobs[job_id].status = "queued"
    _ensure_runner()
    _queue.put(job_id)
    return JSONResponse({"id": job_id, "status": "queued"}, status_code=202)


@app.get("/jobs/{job_id}")
def get_job(job_id: str) -> dict[str, Any]:
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job is not None:
            job.last_polled_at = time.monotonic()
    if job is None:
        raise HTTPException(status_code=404, detail="unknown job")  # e.g. the worker restarted
    status = "queued" if job.status == "uploading" else job.status
    done = status == "done"
    return {
        "status": status,
        "text": job.text if done else "",
        "segments": job.segments if done else [],
        "error": job.error,
    }
