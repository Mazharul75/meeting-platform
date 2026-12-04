"""Free meeting transcripts: open-source Whisper, no per-minute billing. Transcribes the
finished recording's parts (in order) instead of a live, low-gain microphone stream, so normal
speaking volume is picked up correctly.

Two engines, chosen by configuration:
  * built-in: the small "tiny" model inside this process (fits Render's free 512MB, but it is
    unusable for Bangla - about 110% word errors in testing); used only while no worker token
    is configured;
  * worker: a separate service (transcriber_worker/, run free on a company PC) with a Bangla
    fine-tuned model - about 20% word errors on the same test. Its current address comes from
    worker_registry (reported by the worker itself, or TRANSCRIPTION_WORKER_URL).
"""
from __future__ import annotations

import asyncio
import logging
import math
import tempfile
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from app.config import get_settings
from app.services.transcript_tools import Vocabulary, apply_vocabulary

if TYPE_CHECKING:
    from faster_whisper import WhisperModel

log = logging.getLogger("transcription")

# "tiny" - Render's free plan has only 512MB RAM for the whole process, and "base" plus its
# runtime (ctranslate2/onnxruntime) was pushing it over that and getting OOM-killed (the
# process restarting with no Python traceback, right after each transcription, is the
# signature of that - not an application error). "tiny" trades some accuracy for a much
# smaller footprint; cpu_threads=1 avoids ctranslate2 allocating a scratch buffer per thread.
WHISPER_MODEL_SIZE = "tiny"

MAX_PART_TEXT = 200_000  # characters kept per part - a 4-minute part is a few thousand at most
MAX_SEGMENTS = 2_000  # per part; a 4-minute part has a few dozen
_MIME_BY_SUFFIX = {".webm": "video/webm", ".mp4": "video/mp4"}
# Worth waiting out: the worker (or its tunnel) is starting, restarting or briefly unreachable.
# 52x are Cloudflare's "origin unreachable / timed out" codes, 530 is "tunnel offline".
_RETRY_STATUSES = {502, 503, 504, 520, 521, 522, 523, 524, 530}
_RETRY_WAIT_SECONDS = 20
# A short outage (tunnel reconnecting, worker restarting) is waited out; a worker PC that is
# switched off fails the part after this long instead of keeping the user waiting for an hour.
_UNREACHABLE_GIVE_UP_SECONDS = 300
_HEALTH_CHECK_SECONDS = 30  # before a transcript starts: is the worker there at all?
_POLL_SECONDS = 5
_REQUEST_TIMEOUT = 120  # one upload or status check; the transcription itself runs on the worker

# Replaceable in tests: how requests are sent and how waiting happens.
_transport: httpx.AsyncBaseTransport | None = None
_sleep: Callable[[float], Awaitable[None]] = asyncio.sleep

OFFLINE_MESSAGE = "The transcription computer is offline. Ask the person who runs it to start it, then try again."
FAILED_MESSAGE = "The transcript could not be made. Please try again."
OUT_OF_MEMORY_MESSAGE = (
    "The transcription computer ran out of memory. Close other programs on it, then try again."
)


@dataclass
class PartText:
    """One part's transcript: the plain text, and the same text in timed pieces."""

    text: str
    segments: list[dict[str, Any]] = field(default_factory=list)  # [{"start": seconds, "text": ...}]


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        return None
    return float(value)


def clean_segments(raw: object, vocabulary: Vocabulary | None = None) -> list[dict[str, Any]]:
    """Keeps only well-formed pieces from a worker's answer: a finite start time >= 0 and text.
    Optional extras are kept when valid: `end` (> start), `language` ("bn"/"en") and
    `confidence` (0..1, how sure the speech model was). The company vocabulary is applied."""
    segments: list[dict[str, Any]] = []
    if not isinstance(raw, list):
        return segments
    total = 0
    for item in raw[:MAX_SEGMENTS]:
        if not isinstance(item, dict):
            continue
        start, text = _number(item.get("start")), item.get("text")
        if start is None or start < 0 or not isinstance(text, str):
            continue
        text = text.strip()
        if vocabulary is not None:
            text = apply_vocabulary(text, vocabulary)
        total += len(text)
        if not text or total > MAX_PART_TEXT:
            continue
        seg: dict[str, Any] = {"start": round(start, 2), "text": text}
        end = _number(item.get("end"))
        if end is not None and end > start:
            seg["end"] = round(end, 2)
        if item.get("language") in ("bn", "en"):
            seg["language"] = item["language"]
        confidence = _number(item.get("confidence"))
        if confidence is not None and 0 <= confidence <= 1:
            seg["confidence"] = round(confidence, 2)
        segments.append(seg)
    return segments


class TranscriptionError(RuntimeError):
    """`user_message` is short, plain and safe to show on the recording page."""

    def __init__(self, detail: str, user_message: str = FAILED_MESSAGE) -> None:
        super().__init__(detail)
        self.user_message = user_message


class WorkerOffline(TranscriptionError):
    def __init__(self, detail: str = "transcription worker unreachable") -> None:
        super().__init__(detail, OFFLINE_MESSAGE)


@lru_cache
def _model() -> WhisperModel:
    from faster_whisper import WhisperModel

    return WhisperModel(WHISPER_MODEL_SIZE, device="cpu", compute_type="int8", cpu_threads=1)


LANGUAGES = ("auto", "bn", "en")  # what the people in the recording spoke


def _local_segment(seg: Any) -> dict[str, Any]:
    out = {"start": seg.start, "end": getattr(seg, "end", None), "text": seg.text}
    logprob = getattr(seg, "avg_logprob", None)
    if isinstance(logprob, int | float) and math.isfinite(logprob):
        out["confidence"] = min(1.0, math.exp(logprob))
    return out


def _transcribe_local(
    data: bytes, suffix: str, language: str = "auto", vocabulary: Vocabulary | None = None
) -> PartText:
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as f:
        f.write(data)
        path = Path(f.name)
    try:
        segments, _info = _model().transcribe(
            str(path), beam_size=1, vad_filter=True, language=None if language == "auto" else language
        )
        timed = clean_segments([_local_segment(seg) for seg in segments], vocabulary)
        return PartText(text=" ".join(seg["text"] for seg in timed), segments=timed)
    finally:
        path.unlink(missing_ok=True)


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=_REQUEST_TIMEOUT, transport=_transport)


async def _request(
    client: httpx.AsyncClient, method: str, url: str, deadline: float, **kwargs: Any
) -> httpx.Response:
    """One call to the worker, retried while it is unreachable or waking up - for at most
    _UNREACHABLE_GIVE_UP_SECONDS, and never past the part's deadline."""
    deadline = min(deadline, time.monotonic() + _UNREACHABLE_GIVE_UP_SECONDS)
    while True:
        try:
            resp = await client.request(method, url, **kwargs)
        except httpx.TransportError as exc:
            problem = type(exc).__name__
        else:
            if resp.status_code not in _RETRY_STATUSES:
                return resp
            problem = f"HTTP {resp.status_code}"
        if time.monotonic() + _RETRY_WAIT_SECONDS > deadline:
            raise WorkerOffline(f"transcription worker unreachable: {problem}")
        log.warning("transcription worker not reachable (%s), retrying", problem)
        await _sleep(_RETRY_WAIT_SECONDS)


async def check_worker(url: str) -> None:
    """Fails fast (WorkerOffline) when the worker cannot be reached at all, instead of letting
    the user wait minutes for the first part to time out."""
    deadline = time.monotonic() + _HEALTH_CHECK_SECONDS
    async with _client() as client:
        while True:
            try:
                resp = await client.get(url.rstrip("/") + "/healthz", timeout=10)
                if resp.status_code == 200:
                    return
                problem = f"HTTP {resp.status_code}"
            except httpx.TransportError as exc:
                problem = type(exc).__name__
            if time.monotonic() + 5 > deadline:
                raise WorkerOffline(f"transcription worker health check failed: {problem}")
            await _sleep(5)


async def _transcribe_remote(
    data: bytes,
    suffix: str,
    url: str,
    token: str,
    budget_seconds: int,
    key: str,
    language: str = "auto",
    vocabulary: Vocabulary | None = None,
) -> PartText:
    """Uploads the part as a job, then polls for the result - no request is long-running, so a
    tunnel or proxy that cuts slow requests off (Cloudflare: 100 seconds) does not matter.
    The idempotency key makes a retried upload return the worker's existing job instead of
    queueing the same part twice."""
    base = url.rstrip("/")
    headers = {"Authorization": f"Bearer {token}", "Idempotency-Key": key}
    files = {"file": (f"part{suffix}", data, _MIME_BY_SUFFIX.get(suffix, "application/octet-stream"))}
    deadline = time.monotonic() + budget_seconds
    form = {"language": language}
    if vocabulary is not None and vocabulary.hotwords:
        form["hotwords"] = vocabulary.hotwords  # names the English model should listen for
    async with _client() as client:
        for attempt in (1, 2):  # a worker that restarted has forgotten the job: upload it once more
            resp = await _request(
                client, "POST", f"{base}/jobs", deadline, files=files, data=form, headers=headers
            )
            if resp.status_code != 202:
                raise TranscriptionError(f"transcription worker refused the job: HTTP {resp.status_code}")
            job_url = f"{base}/jobs/{resp.json()['id']}"
            while True:
                await _sleep(_POLL_SECONDS)
                resp = await _request(client, "GET", job_url, deadline, headers=headers)
                if resp.status_code == 404 and attempt == 1:
                    log.warning("transcription worker lost the job, uploading the part again")
                    break
                if resp.status_code != 200:
                    raise TranscriptionError(f"transcription job lost: HTTP {resp.status_code}")
                body = resp.json()
                if body.get("status") == "done":
                    segments = clean_segments(body.get("segments"), vocabulary)
                    text = body.get("text", "")
                    text = text.strip() if isinstance(text, str) else ""
                    if segments:  # the timed pieces already carry the vocabulary fixes
                        text = " ".join(seg["text"] for seg in segments)
                    elif vocabulary is not None:
                        text = apply_vocabulary(text, vocabulary)
                    return PartText(text=text[:MAX_PART_TEXT], segments=segments)
                if body.get("status") == "failed":
                    if body.get("error") == "out_of_memory":
                        raise TranscriptionError("transcription worker ran out of memory", OUT_OF_MEMORY_MESSAGE)
                    raise TranscriptionError("transcription worker could not transcribe this part")
                if time.monotonic() >= deadline:
                    raise TranscriptionError("transcription timed out")
    raise TranscriptionError("transcription worker lost the job twice")


async def transcribe_part(
    data: bytes,
    suffix: str,
    worker_url: str = "",
    key: str = "",
    language: str = "auto",
    vocabulary: Vocabulary | None = None,
) -> PartText:
    """Transcribes one recording part (a self-contained webm/mp4 file) and returns its text.
    worker_url: the worker's current address (see worker_registry); empty = built-in model.
    key: identifies the part, so the worker never queues the same part twice.
    language: what was spoken - "auto" (Bangla, English or mixed), "bn" or "en".
    vocabulary: the company's own words (corrections applied to the text, terms sent as hints)."""
    if worker_url:
        settings = get_settings()
        return await _transcribe_remote(
            data,
            suffix,
            worker_url,
            settings.transcription_worker_token,
            settings.transcription_timeout_seconds,
            key,
            language,
            vocabulary,
        )
    part = await asyncio.to_thread(_transcribe_local, data, suffix, language, vocabulary)
    return PartText(text=part.text[:MAX_PART_TEXT], segments=part.segments)
