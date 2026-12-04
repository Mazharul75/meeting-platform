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
  WHISPER_BEAM_SIZE default 5: fewer errors (Bangla characters 3.5% vs 4.0% on the mixed test),
                    ~20-40% slower than 1 (greedy)
  WHISPER_BATCH_SIZE default 4: batched decoding, ~2.8x faster and slightly more accurate on
                    long parts; 0 = one chunk at a time (uses less memory)
  CPU_THREADS       default 2
  APP_URL           optional - the meeting app (e.g. https://<app>.onrender.com). When set, the
                    worker reports its current tunnel address to the app, so nobody has to update
                    Render by hand after a restart (a free quick tunnel's address changes each time)
  TUNNEL_METRICS_URL  where cloudflared's metrics server listens (default http://127.0.0.1:20241)
  WORKER_TMP        folder for uploaded parts while they wait (default: <system temp>/csoft-worker)
  WHISPER_ENGLISH_MODEL  model that spots English sentences and writes them in English
                    (default "base", multilingual, ~150 MB; "small" is more accurate, ~0.5 GB)

Each job says which language was spoken: "bn" (Bangla model only), "en" (English model only) or
"auto" (default, for Bangla, English and mixed meetings): the Bangla model transcribes the part,
then every sentence the English model clearly hears as English is written again in English, and
common English words left in Bangla letters ("মিটিং") get their English spelling back.
"""
from __future__ import annotations

import hmac
import logging
import math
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
from fastapi import FastAPI, File, Form, Header, HTTPException, Request, Response, UploadFile
from fastapi.responses import JSONResponse

MAX_UPLOAD_BYTES = 60 * 1024 * 1024
DEFAULT_MODEL = "IamSanjid/tugstugi_bengaliai-regional-asr_whisper-medium-ct2"
DEFAULT_ENGLISH_MODEL = "base"
LANGUAGES = ("auto", "bn", "en")
SAMPLE_RATE = 16_000
# A sentence counts as English when the English model is this sure, and English is clearly
# ahead of Bangla. Short or uncertain sentences stay Bangla - Bangla is the safer guess here.
ENGLISH_MIN_PROBABILITY = 0.6
ENGLISH_MIN_SECONDS = 0.8
RUN_MAX_SECONDS = 25.0  # Whisper hears 30 s at a time; a run stays inside one window
RUN_PAD_SECONDS = 0.4  # extra audio kept around a run, so its first and last syllables are not cut
LEAD_IN_SECONDS = 0.3  # silence put before each run: Whisper drops a first syllable that starts at 0 s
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
    language: str = "auto"  # what was spoken: "auto", "bn" or "en"
    hotwords: str = ""  # company names and terms the English model should listen for
    status: str = "queued"  # uploading | queued | running | done | failed
    text: str = ""
    segments: list[dict[str, Any]] = field(default_factory=list)  # timed pieces of the text
    error: str = ""  # why it failed: "out_of_memory" or "failed"
    finished_at: float = 0.0
    last_polled_at: float = field(default_factory=time.monotonic)


_model: Any = None
_model_error = ""  # why the last attempt to load the model failed ("" = no failure)
_model_lock = threading.Lock()
_english_model: Any = None
_english_lock = threading.Lock()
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


def _get_english_model() -> Any:
    global _english_model
    with _english_lock:
        if _english_model is None:
            from faster_whisper import WhisperModel

            _english_model = WhisperModel(
                os.environ.get("WHISPER_ENGLISH_MODEL", DEFAULT_ENGLISH_MODEL),
                device="cpu",
                compute_type="int8",
                cpu_threads=int(os.environ.get("CPU_THREADS", "2")),
            )
        return _english_model


def _decode(path: Path) -> Any:
    from faster_whisper.audio import decode_audio

    return decode_audio(str(path), sampling_rate=SAMPLE_RATE)


def is_english(probabilities: list[tuple[str, float]]) -> bool:
    p = dict(probabilities)
    english, bangla = p.get("en", 0.0), p.get("bn", 0.0)
    return english >= ENGLISH_MIN_PROBABILITY and english > 2 * bangla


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


def confidence(avg_logprob: float) -> float:
    """Whisper's average log-probability of a segment's words as 0..1 (1 = completely sure).
    The app marks lines below about 0.45 for a human to check."""
    try:
        return round(min(1.0, max(0.0, math.exp(avg_logprob))), 2)
    except (OverflowError, TypeError, ValueError):
        return 0.0


def _transcribe_file(path: Path, language: str = "auto", hotwords: str = "") -> list[dict[str, Any]]:
    """The part's speech as segments: [{"start": seconds, "end": seconds, "text": ...}]."""
    if language == "en":
        segments = _transcribe_with(_get_english_model(), path, "en", hotwords)
        return [{**seg, "language": "en"} for seg in segments]
    if language == "bn":
        segments = _transcribe_with(_get_model(), path, os.environ.get("WHISPER_LANGUAGE", "bn") or None)
        return [{**seg, "language": "bn"} for seg in segments]
    return _routed(path, hotwords)


def _speech_chunks(audio: Any) -> list[tuple[float, float]]:
    """Where people speak, split at short pauses - usually the end of a sentence (seconds)."""
    from faster_whisper.vad import VadOptions, get_speech_timestamps

    stamps = get_speech_timestamps(audio, VadOptions(min_silence_duration_ms=300, speech_pad_ms=200))
    return [(t["start"] / SAMPLE_RATE, t["end"] / SAMPLE_RATE) for t in stamps]


def language_runs(
    chunks: list[tuple[float, float, str | None]], max_seconds: float = RUN_MAX_SECONDS
) -> list[tuple[float, float, str]]:
    """Joins neighbouring chunks of the same language into runs (at most `max_seconds` long), so
    each model hears whole sentences in its own language. A chunk too short to judge (None)
    goes with the language before it, or after it at the very start; Bangla if nothing is known."""
    known = [lang for _s, _e, lang in chunks if lang]
    previous = known[0] if known else "bn"
    runs: list[list[Any]] = []
    for start, end, lang in chunks:
        lang = lang or previous
        previous = lang
        if runs and runs[-1][2] == lang and end - runs[-1][0] <= max_seconds:
            runs[-1][1] = end
        else:
            runs.append([start, end, lang])
    return [(float(a), float(b), str(c)) for a, b, c in runs]


def padded(runs: list[tuple[float, float, str]], total: float, pad: float = RUN_PAD_SECONDS) -> list[tuple[float, float, str]]:
    """Widens each run by up to `pad` seconds, but never past half the silence to its neighbour,
    so no word is heard twice by two runs."""
    out = []
    for i, (start, end, lang) in enumerate(runs):
        before = start - runs[i - 1][1] if i else start
        after = runs[i + 1][0] - end if i + 1 < len(runs) else total - end
        out.append((max(0.0, start - min(pad, before / 2 if i else before)),
                    min(total, end + min(pad, after / 2 if i + 1 < len(runs) else after)), lang))
    return out


def _routed(path: Path, hotwords: str = "") -> list[dict[str, Any]]:
    """Mixed meetings: every sentence goes to the model for its own language. The English model
    judges each pause-to-pause chunk (it knows both languages); Bangla runs go to the Bangla
    model, English runs to the English model, so neither has to write the other's language."""
    audio = _decode(path)
    english_model = _get_english_model()
    labelled: list[tuple[float, float, str | None]] = []
    for start, end in _speech_chunks(audio):
        lang: str | None = None
        if end - start >= ENGLISH_MIN_SECONDS:
            clip = audio[int(start * SAMPLE_RATE) : int(end * SAMPLE_RATE)]
            _lang, _prob, probabilities = english_model.detect_language(clip)
            lang = "en" if is_english(probabilities) else "bn"
        labelled.append((start, end, lang))
    out: list[dict[str, Any]] = []
    total = len(audio) / SAMPLE_RATE
    lead = int(LEAD_IN_SECONDS * SAMPLE_RATE)
    for start, end, lang in padded(language_runs(labelled), total):
        clip = audio[int(start * SAMPLE_RATE) : int(end * SAMPLE_RATE)]
        if hasattr(clip, "dtype"):  # real audio (numpy); tests pass plain lists
            import numpy as np

            clip = np.concatenate([np.zeros(lead, dtype=clip.dtype), clip])
            start -= LEAD_IN_SECONDS  # times below are shifted back by the added silence
        model = english_model if lang == "en" else _get_model()
        segments, _info = model.transcribe(
            clip,
            language=lang,
            beam_size=int(os.environ.get("WHISPER_BEAM_SIZE", "5")),
            condition_on_previous_text=False,
            initial_prompt=(os.environ.get("WHISPER_PROMPT") or None) if lang == "bn" else None,
            # Company terms only for English: any prompt text hurt the Bangla model in testing.
            hotwords=(hotwords or None) if lang == "en" else None,
        )
        for seg in segments:
            text = clean_segment_text(seg.text)
            if lang == "bn":
                text = english_loanwords(text)
            if text:
                out.append({
                    "start": round(max(0.0, start + seg.start), 2),
                    "end": round(start + min(seg.end, end - start), 2),
                    "text": text,
                    "language": lang,
                    "confidence": confidence(seg.avg_logprob),
                })
    return out


def _transcribe_with(model: Any, path: Path, language: str | None, hotwords: str = "") -> list[dict[str, Any]]:
    options: dict[str, Any] = {
        "language": language,
        # Off by default: a mixed Bangla/English hint prompt raised the default model's word
        # errors from 18.8% to 50.8% in testing. Only set WHISPER_PROMPT after measuring it.
        "initial_prompt": os.environ.get("WHISPER_PROMPT") or None,
        "beam_size": int(os.environ.get("WHISPER_BEAM_SIZE", "5")),
        "condition_on_previous_text": False,  # stops one bad sentence repeating through the rest
    }
    if hotwords:
        options["hotwords"] = hotwords
    batch_size = int(os.environ.get("WHISPER_BATCH_SIZE", "4"))
    if batch_size > 0:
        # Batched: splits the part at pauses and decodes several chunks at once. On a 5.9-minute
        # Bangla part: ~200 s instead of an estimated ~565 s, word errors 21.0% instead of 23.5%.
        segments, _info = _batched(model).transcribe(str(path), batch_size=batch_size, **options)
    else:
        segments, _info = model.transcribe(
            str(path), vad_filter=True, vad_parameters={"min_silence_duration_ms": 500}, **options
        )
    cleaned = ((seg, clean_segment_text(seg.text)) for seg in segments)
    return [
        {"start": round(seg.start, 2), "end": round(seg.end, 2), "text": text, "confidence": confidence(seg.avg_logprob)}
        for seg, text in cleaned
        if text
    ]


# Artifacts seen at the start of segments in testing (4 of 25 clips with beam 1): a broken
# character from a half-decoded token, and a stray English word glued straight onto the Bangla
# ("opportunityজার্মানির"). Real English is never glued to a Bangla letter without a space - the
# Bangla model writes English speech in Bangla script anyway - so both are safe to remove.
_GLUED_LATIN_START = re.compile(r"^\s*[A-Za-z]+(?=[ঀ-৿])")


# Office English that the Bangla model writes in Bangla letters. Only words that are clearly
# English: ordinary Bangla words that look the same (কল = tap, call) are deliberately left out.
LOANWORDS = {
    "মিটিং": "meeting", "প্রজেক্ট": "project", "ডেডলাইন": "deadline", "আপডেট": "update", "রিপোর্ট": "report",
    "ক্লায়েন্ট": "client", "ক্লাইয়েন্ট": "client", "বাজেট": "budget", "টিম": "team", "ইমেইল": "email",
    "ই-মেইল": "email", "মেইল": "mail", "অফিস": "office", "প্রেজেন্টেশন": "presentation", "স্লাইড": "slide",
    "ডিজাইন": "design", "ওয়েবসাইট": "website", "অ্যাপ": "app", "সফটওয়্যার": "software", "সার্ভার": "server",
    "ডাটাবেস": "database", "ডেটাবেস": "database", "কোড": "code", "রিভিউ": "review", "টেস্ট": "test",
    "টেস্টিং": "testing", "বাগ": "bug", "ফিক্স": "fix", "রিলিজ": "release", "লঞ্চ": "launch", "ফিচার": "feature",
    "প্ল্যান": "plan", "শিডিউল": "schedule", "টাস্ক": "task", "টার্গেট": "target", "ইস্যু": "issue",
    "প্রবলেম": "problem", "সলিউশন": "solution", "সাপোর্ট": "support", "সিস্টেম": "system", "ডেটা": "data",
    "ডাটা": "data", "ফাইল": "file", "ফোল্ডার": "folder", "লিংক": "link", "পাসওয়ার্ড": "password",
    "অ্যাকাউন্ট": "account", "ইনভয়েস": "invoice", "পেমেন্ট": "payment", "সেলস": "sales", "মার্কেটিং": "marketing",
    "কাস্টমার": "customer", "প্রোডাক্ট": "product", "ম্যানেজার": "manager", "ম্যানেজমেন্ট": "management",
    "ইন্টার্ন": "intern", "ট্রেনিং": "training", "ইন্টারভিউ": "interview", "কনফার্ম": "confirm",
    "অ্যাপ্রুভ": "approve", "ফিডব্যাক": "feedback", "ড্রাফট": "draft", "ডকুমেন্ট": "document",
    "ডকুমেন্টেশন": "documentation", "ভার্সন": "version", "মোবাইল": "mobile", "ল্যাপটপ": "laptop",
    "কম্পিউটার": "computer", "ইন্টারনেট": "internet", "নেটওয়ার্ক": "network", "সিকিউরিটি": "security",
    "রিকোয়ারমেন্ট": "requirement", "ডেমো": "demo", "স্প্রিন্ট": "sprint", "রিমাইন্ডার": "reminder",
    "অ্যাসাইন": "assign", "অ্যাসাইনমেন্ট": "assignment", "প্রায়োরিটি": "priority", "স্ট্যাটাস": "status",
    "অ্যাকশন": "action", "এজেন্ডা": "agenda", "ডিসকাস": "discuss", "ফলোআপ": "follow-up", "ব্যাকআপ": "backup",
}
# Bangla endings kept after the English word: "মিটিংয়ে" -> "meeting-এ", "প্রজেক্টের" -> "project-এর".
_ENDINGS = {
    "য়ের": "-এর", "য়ে": "-এ", "ের": "-এর", "এর": "-এর", "র": "-এর", "ে": "-এ", "তে": "-এ", "টা": "-টা",
    "টি": "-টি", "গুলো": "-গুলো", "গুলি": "-গুলো", "কে": "-কে", "ও": "-ও", "ই": "-ই",
}
_BN_WORD = re.compile(r"[\u0980-\u09ff-]+")


def _loanword(word: str) -> str:
    if word in LOANWORDS:
        return LOANWORDS[word]
    for ending in sorted(_ENDINGS, key=len, reverse=True):
        stem = word[: -len(ending)]
        if word.endswith(ending) and stem in LOANWORDS:
            return LOANWORDS[stem] + _ENDINGS[ending]
    return word


def english_loanwords(text: str) -> str:
    """Gives common English office words written in Bangla letters their English spelling back."""
    return _BN_WORD.sub(lambda m: _loanword(m.group(0)), text)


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
        segments = _transcribe_file(job.path, job.language, job.hotwords)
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
    file: UploadFile = File(...),
    language: str = Form("auto"),
    hotwords: str = Form("", max_length=400),
    idempotency_key: str = Header(default="", max_length=100),
) -> JSONResponse:
    suffix = Path(file.filename or "part.webm").suffix.lower()
    if suffix not in (".webm", ".mp4"):
        raise HTTPException(status_code=415, detail="unsupported file type")
    if language not in LANGUAGES:
        raise HTTPException(status_code=422, detail="language must be auto, bn or en")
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
        _jobs[job_id] = Job(
            path=path, key=idempotency_key, language=language, hotwords=" ".join(hotwords.split()), status="uploading"
        )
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
