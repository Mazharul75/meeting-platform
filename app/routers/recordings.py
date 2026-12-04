"""Recording API (start, upload-url, complete, finish), library, playback, download, delete."""
from __future__ import annotations

import asyncio
import logging
import re
import uuid
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.clock import utcnow
from app.config import get_settings
from app.db import get_db, get_sessionmaker
from app.deps import admin_user, current_user
from app.models import AgendaItem, Attendance, Meeting, Recording, RecordingPart, User
from app.security import permissions as perm
from app.security import ratelimit
from app.services import audit, collab, insights, notifications, transcription, vocabulary, worker_registry
from app.services import meetings as meeting_svc
from app.services import transcript_tools as tt
from app.services.storage import EXT_BY_MIME, Storage, StorageError, get_storage, part_path
from app.templating import fmt_dt, fmt_duration, templates

router = APIRouter()
log = logging.getLogger("app")

MAX_PARTS = 500
MAX_PART_BYTES_HARD = 50 * 1024 * 1024  # the free storage limit; the bucket enforces 45 MB
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def normalize_mime(mime: str) -> str | None:
    """Map a MediaRecorder mime string to the two types the bucket accepts."""
    base = mime.split(";")[0].strip().lower()
    if base in ("video/mp4", "audio/mp4"):
        return "video/mp4"
    if base in ("video/webm", "audio/webm"):
        return "video/webm"
    return None


def _json_error(status: int, code: str) -> JSONResponse:
    return JSONResponse({"error": code}, status_code=status)


# ------------------------------------------------------------------------------ start


class StartBody(BaseModel):
    mime_type: str = Field(max_length=100)
    consent: bool = False


@router.post("/api/meetings/{meeting_id}/recordings", response_model=None)
async def start_recording(
    request: Request,
    meeting_id: uuid.UUID,
    body: StartBody,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    ratelimit.enforce(f"rec_start:{user.id}", 30, 3600)
    meeting, _ = await perm.require_meeting_access(db, user, meeting_id, "record")
    if not body.consent:  # consent is enforced on the server, not only in the browser
        return _json_error(400, "consent_required")
    mime = normalize_mime(body.mime_type)
    if mime is None:
        return _json_error(400, "unsupported_format")
    if meeting.status not in ("scheduled", "live"):
        return _json_error(409, "meeting_closed")
    if meeting_svc.storage_nearly_full(await meeting_svc.storage_used_bytes(db)):
        # Refused before it starts: once the free storage is full, uploads fail mid-meeting.
        return _json_error(507, "storage_full")
    if meeting.status == "scheduled":
        meeting_svc.transition(meeting, "live")
    settings = get_settings()
    now = utcnow()
    recording = Recording(
        id=uuid.uuid4(),
        meeting_id=meeting.id,
        status="recording",
        mime_type=mime,
        part_seconds=settings.part_seconds,
        created_by=user.id,
        consent_at=now,
        created_at=now,
    )
    db.add(recording)
    await db.flush()
    await audit.log(
        db, "recording.consent", actor=user.id, target_type="recording", target_id=recording.id, request=request
    )
    await audit.log(
        db, "recording.start", actor=user.id, target_type="recording", target_id=recording.id, request=request,
        details={"meeting_id": str(meeting.id), "mime": mime},
    )
    await db.commit()
    return JSONResponse(
        {
            "recording_id": str(recording.id),
            "mime_type": mime,
            "part_seconds": settings.part_seconds,
            "timeslice_ms": settings.timeslice_ms,
            "max_part_bytes": settings.max_part_bytes,
        },
        status_code=201,
    )


# ----------------------------------------------------------------------- upload + verify


def _valid_part_number(n: int) -> None:
    if not 1 <= n <= MAX_PARTS:
        raise perm.not_found()


async def _part(db: AsyncSession, recording_id: uuid.UUID, n: int) -> RecordingPart | None:
    return (
        await db.execute(
            select(RecordingPart).where(RecordingPart.recording_id == recording_id, RecordingPart.part_number == n)
        )
    ).scalar_one_or_none()


@router.post("/api/recordings/{recording_id}/parts/{n}/upload-url", response_model=None)
async def part_upload_url(
    request: Request,
    recording_id: uuid.UUID,
    n: int,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
    storage: Storage = Depends(get_storage),
) -> Response:
    ratelimit.enforce(f"upload_url:{user.id}", 240, 60)
    recording, meeting, _ = await perm.load_recording_for(db, user, recording_id, "record")
    _valid_part_number(n)
    if recording.parts_expected is not None and n > recording.parts_expected:
        # Finished recordings only take back parts that were missing (crash recovery), never
        # new ones that would silently change what plays back.
        return _json_error(409, "recording_finished")
    part = await _part(db, recording.id, n)
    if part is not None and part.status == "verified":
        return _json_error(409, "already_verified")
    if part is None:
        # The server alone chooses the path; the browser cannot.
        part = RecordingPart(
            recording_id=recording.id,
            part_number=n,
            storage_path=part_path(meeting.id, recording.id, n, recording.mime_type),
            status="pending",
        )
        db.add(part)
        await db.flush()
    try:
        signed = await storage.create_upload(part.storage_path, recording.mime_type, upsert=True)
    except (StorageError, OSError) as exc:
        raise HTTPException(status_code=503, detail="Storage is not available right now.") from exc
    await db.commit()
    return JSONResponse(
        {
            "url": signed.url,
            "method": signed.method,
            "body_kind": signed.body_kind,
            "headers": signed.headers,
            "content_type": recording.mime_type,
            "expires_in": get_settings().upload_url_ttl_seconds,
        }
    )


class CompleteBody(BaseModel):
    size_bytes: int = Field(gt=0, le=MAX_PART_BYTES_HARD)
    duration_ms: int = Field(ge=0, le=24 * 3600 * 1000)
    sha256: str = Field(min_length=64, max_length=64)


@router.post("/api/recordings/{recording_id}/parts/{n}/complete", response_model=None)
async def part_complete(
    request: Request,
    recording_id: uuid.UUID,
    n: int,
    body: CompleteBody,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
    storage: Storage = Depends(get_storage),
) -> Response:
    recording, _, _ = await perm.load_recording_for(db, user, recording_id, "record")
    _valid_part_number(n)
    sha = body.sha256.lower()
    if not _SHA256_RE.match(sha):
        return _json_error(422, "bad_checksum")
    part = await _part(db, recording.id, n)
    if part is None:  # an upload link was never requested for this part
        raise perm.not_found()
    if part.status == "verified" and part.size_bytes == body.size_bytes:
        return JSONResponse({"status": "verified"})  # safe to retry
    try:
        actual = await storage.stat(part.storage_path)
    except (StorageError, OSError) as exc:
        raise HTTPException(status_code=503, detail="Storage is not available right now.") from exc
    if actual is None:
        return _json_error(409, "not_in_storage")
    if actual != body.size_bytes:
        part.status = "uploaded"
        await db.commit()
        return _json_error(409, "size_mismatch")
    part.status = "verified"
    part.size_bytes = actual
    part.duration_ms = body.duration_ms
    part.sha256 = sha
    part.uploaded_at = utcnow()
    await db.commit()
    return JSONResponse({"status": "verified"})


class FinishBody(BaseModel):
    parts_expected: int = Field(ge=0, le=MAX_PARTS)


@router.post("/api/recordings/{recording_id}/finish", response_model=None)
async def finish_recording(
    request: Request,
    recording_id: uuid.UUID,
    body: FinishBody,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Idempotent: recomputes ready / partial / failed from what storage has confirmed."""
    recording, _, _ = await perm.load_recording_for(db, user, recording_id, "record")
    verified = {p.part_number: p for p in recording.parts if p.status == "verified"}
    expected = body.parts_expected
    missing = [n for n in range(1, expected + 1) if n not in verified]
    if expected == 0:
        status = "failed"  # nothing recorded
    elif missing:
        status = "partial"
    else:
        status = "ready"
    recording.parts_expected = expected
    recording.status = status
    recording.total_bytes = sum(p.size_bytes or 0 for p in verified.values())
    recording.total_duration_ms = sum(p.duration_ms or 0 for p in verified.values())
    if recording.finished_at is None:
        recording.finished_at = utcnow()
    await audit.log(
        db, "recording.finish", actor=user.id, target_type="recording", target_id=recording.id, request=request,
        details={"status": status, "missing": len(missing)},
    )
    await db.commit()
    return JSONResponse({"status": status, "missing": missing})


class NoteBody(BaseModel):
    code: str = Field(max_length=40)


_NOTE_CODES = {"tab_hidden", "tab_hidden_stopped", "device_lost", "offline"}


@router.post("/api/recordings/{recording_id}/note", response_model=None)
async def recording_note(
    request: Request,
    recording_id: uuid.UUID,
    body: NoteBody,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """The recorder tells the audit trail about things like a hidden tab or a lost microphone."""
    ratelimit.enforce(f"rec_note:{user.id}", 60, 60)
    recording, _, _ = await perm.load_recording_for(db, user, recording_id, "record")
    if body.code not in _NOTE_CODES:
        return _json_error(422, "bad_code")
    await audit.log(
        db, "recording.note", actor=user.id, target_type="recording", target_id=recording.id, request=request,
        details={"code": body.code},
    )
    await db.commit()
    return JSONResponse({"ok": True})


class SpeakersBody(BaseModel):
    turns: list[dict[str, Any]] = Field(default_factory=list, max_length=tt.MAX_SPEAKER_TURNS)


@router.post("/api/recordings/{recording_id}/speakers", response_model=None)
async def recording_speakers(
    recording_id: uuid.UUID,
    body: SpeakersBody,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """The recording browser sends who spoke when (LiveKit's active-speaker events), now and
    then while recording and once at the end. Each call replaces the whole list. Only the
    person who made the recording (or an admin) may send it."""
    ratelimit.enforce(f"rec_speakers:{user.id}", 30, 60)
    recording, _, _ = await perm.load_recording_for(db, user, recording_id, "record")
    if recording.created_by != user.id and user.role != "admin":
        raise HTTPException(status_code=403, detail="Only the person who made the recording can send this.")
    recording.speaker_timeline = tt.clean_speaker_timeline(body.turns)
    await db.commit()
    return JSONResponse({"ok": True, "turns": len(recording.speaker_timeline)})


# ------------------------------------------------------------------------------ library


def _visible_recordings_stmt(user: User):  # type: ignore[no-untyped-def]
    return (
        select(Recording)
        .join(Meeting, Recording.meeting_id == Meeting.id)
        .where(perm.visible_meeting_filter(user), Recording.status != "deleted")
        .order_by(Recording.created_at.desc())
    )


@router.get("/recordings", response_model=None)
async def recordings_library(
    request: Request, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)
) -> Response:
    rows = (await db.execute(_visible_recordings_stmt(user).limit(200))).scalars().all()
    template = "_recordings_table.html" if request.headers.get("hx-request") else "recordings.html"
    return templates.TemplateResponse(request, template, {"recordings": rows})


SNIPPET_CHARS = 70  # of context shown on each side of a match


def transcript_snippet(text: str, query: str) -> dict[str, str] | None:
    """The first match with some words around it, split so the page can highlight the match
    without ever inserting HTML."""
    at = text.lower().find(query.lower())
    if at < 0:
        return None
    start, end = max(0, at - SNIPPET_CHARS), min(len(text), at + len(query) + SNIPPET_CHARS)
    return {
        "before": ("…" if start > 0 else "") + text[start:at],
        "match": text[at : at + len(query)],
        "after": text[at + len(query) : end] + ("…" if end < len(text) else ""),
    }


def _like_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


@router.get("/recordings/transcript-search", response_model=None)
async def transcript_search(
    q: str = "", user: User = Depends(current_user), db: AsyncSession = Depends(get_db)
) -> Response:
    """Finds words inside transcripts. Transcripts are for hosts and admins only, so only
    recordings of meetings this user hosts (or all of them, for an admin) are searched."""
    ratelimit.enforce(f"transcript_search:{user.id}", 60, 60)
    query = " ".join(q.split())[:100]
    if len(query) < 2:
        return JSONResponse({"results": []})
    stmt = (
        _visible_recordings_stmt(user)
        .where(
            Recording.transcript_status == "ready",
            Recording.transcript_text.ilike(f"%{_like_escape(query)}%", escape="\\"),
        )
        .limit(20)
    )
    if user.role != "admin":
        stmt = stmt.where(Meeting.host_id == user.id)
    results = []
    for rec in (await db.execute(stmt)).scalars().all():
        snippet = transcript_snippet(rec.transcript_text or "", query)
        if snippet is not None:
            results.append(
                {
                    "id": str(rec.id),
                    "title": rec.meeting.title,
                    "date": fmt_dt(rec.created_at, user.timezone, with_zone=False),
                    **snippet,
                }
            )
    return JSONResponse({"results": results})


# ------------------------------------------------------------------------------- playback


async def _play_links(
    storage: Storage, recording: Recording, download: bool = False
) -> list[dict[str, object]]:
    ttl = get_settings().download_url_ttl_seconds
    links: list[dict[str, object]] = []
    for part in recording.parts:
        if part.status != "verified":
            continue
        url = await storage.create_download_url(part.storage_path, ttl)
        links.append(
            {
                "n": part.part_number,
                "url": url,
                "duration_ms": part.duration_ms or 0,
                "size": part.size_bytes or 0,
            }
        )
    return links


@router.get("/recordings/{recording_id}", response_model=None)
async def recording_view(
    request: Request,
    recording_id: uuid.UUID,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
    storage: Storage = Depends(get_storage),
) -> Response:
    recording, meeting, role = await perm.load_recording_for(db, user, recording_id, "play_recording")
    try:
        links = await _play_links(storage, recording)
    except (StorageError, OSError):
        links = []
    await audit.log(db, "recording.view", actor=user.id, target_type="recording", target_id=recording.id, request=request)
    await db.commit()
    verified = {p.part_number for p in recording.parts if p.status == "verified"}
    missing = [n for n in range(1, (recording.parts_expected or 0) + 1) if n not in verified]
    return templates.TemplateResponse(
        request,
        "recording_view.html",
        {
            "recording": recording,
            "meeting": meeting,
            "links": links,
            "missing": missing,
            "can_download": perm.is_allowed(role, "download_recording"),
            "can_delete": perm.is_allowed(role, "delete_recording"),
            "can_transcript": perm.is_allowed(role, "transcribe"),
            "transcript_config": {
                "url": f"/recordings/{recording.id}/transcript",
                "insightsUrl": f"/recordings/{recording.id}/insights",
                "title": meeting.title,
                # Used for readable download file names and the header inside downloaded files.
                "date": meeting_svc.to_local(recording.created_at, user.timezone).strftime("%Y-%m-%d"),
                "meta": " · ".join(
                    (
                        fmt_dt(recording.created_at, user.timezone),
                        meeting.host.display_name,
                        fmt_duration(recording.total_duration_ms),
                    )
                ),
                "recordingId": str(recording.id),
                "status": recording.transcript_status,
                "language": recording.transcript_language,
            },
            "player_config": {
                "recordingId": str(recording.id),
                "parts": links,
                "refreshUrl": f"/api/recordings/{recording.id}/parts",
                "refreshSeconds": max(60, get_settings().download_url_ttl_seconds - 120),
            },
        },
    )


@router.get("/api/recordings/{recording_id}/parts", response_model=None)
async def recording_part_links(
    recording_id: uuid.UUID,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
    storage: Storage = Depends(get_storage),
) -> Response:
    """Fresh signed links, used by player.js before the old ones expire (after a permission check)."""
    ratelimit.enforce(f"play_links:{user.id}", 60, 60)
    recording, _, _ = await perm.load_recording_for(db, user, recording_id, "play_recording")
    try:
        links = await _play_links(storage, recording)
    except (StorageError, OSError) as exc:
        raise HTTPException(status_code=503, detail="Storage is not available right now.") from exc
    return JSONResponse({"parts": links})


def _download_name(meeting: Meeting, recording: Recording, n: int) -> str:
    safe = re.sub(r"[^A-Za-z0-9_-]+", "-", meeting.title).strip("-")[:40] or "meeting"
    stamp = recording.created_at.strftime("%Y%m%d")
    return f"{safe}-{stamp}-part{n:02d}.{EXT_BY_MIME[recording.mime_type]}"


@router.get("/recordings/{recording_id}/parts/{n}/download", response_model=None)
async def part_download(
    request: Request,
    recording_id: uuid.UUID,
    n: int,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
    storage: Storage = Depends(get_storage),
) -> Response:
    recording, meeting, _ = await perm.load_recording_for(db, user, recording_id, "download_recording")
    _valid_part_number(n)
    part = await _part(db, recording.id, n)
    if part is None or part.status != "verified":
        raise perm.not_found()
    try:
        url = await storage.create_download_url(
            part.storage_path, get_settings().download_url_ttl_seconds, _download_name(meeting, recording, n)
        )
    except (StorageError, OSError) as exc:
        raise HTTPException(status_code=503, detail="Storage is not available right now.") from exc
    await audit.log(
        db, "recording.download", actor=user.id, target_type="recording", target_id=recording.id, request=request,
        details={"part": n},
    )
    await db.commit()
    return RedirectResponse(url, status_code=303)


# ----------------------------------------------------------------------------- transcript


# recording id -> the job that owns it. A job only ever removes its own entry, so a job that
# ends late can never make a newer one look finished.
_transcribing: dict[uuid.UUID, object] = {}
_background_tasks: set[asyncio.Task[None]] = set()  # strong refs so a running job is never garbage-collected
# One transcription at a time in this process: at most one recording part (up to
# max_part_bytes) is held in memory, which keeps the 512 MB Render instance safe, and the
# office PC's worker runs one job at a time anyway. Later jobs wait their turn.
_job_slot = asyncio.Semaphore(1)


def _claim(recording_id: uuid.UUID) -> object:
    """Marks the recording as being transcribed. Call it with no `await` between checking
    `_transcribing` and here, so two simultaneous requests can never start two jobs."""
    owner = object()
    _transcribing[recording_id] = owner
    return owner


def _launch(recording: Recording, actor_id: uuid.UUID, storage: Storage, owner: object) -> None:
    language = recording.transcript_language or "auto"
    task = asyncio.create_task(
        _run_transcript(recording.id, actor_id, storage, EXT_BY_MIME[recording.mime_type], owner, language)
    )
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


async def _pending_parts(recording_id: uuid.UUID) -> list[tuple[uuid.UUID, str]]:
    async with get_sessionmaker()() as db:
        rows = await db.execute(
            select(RecordingPart.id, RecordingPart.storage_path)
            .where(
                RecordingPart.recording_id == recording_id,
                RecordingPart.status == "verified",
                RecordingPart.transcript_text.is_(None),
            )
            .order_by(RecordingPart.part_number)
        )
        return [(part_id, path) for part_id, path in rows.all()]


async def _worker_url_or_offline() -> str:
    async with get_sessionmaker()() as db:
        url = await worker_registry.current_url(db)
    if not url and worker_registry.worker_configured():
        raise transcription.WorkerOffline("no fresh worker address registered")
    return url


async def _run_transcript(
    recording_id: uuid.UUID, actor_id: uuid.UUID, storage: Storage, ext: str, owner: object, language: str = "auto"
) -> None:
    """Runs in the background, one part at a time. Each finished part's text is saved straight
    away, so if the job is cut short (Render sleeping or redeploying, the worker restarting)
    a retry continues from the first unfinished part. Built-in Whisper runs in a worker thread
    so the server keeps answering requests (Render restarts the service if its health check
    goes quiet for about a minute)."""
    error: str | None = None
    try:
        try:
            async with _job_slot:
                async with get_sessionmaker()() as db:
                    words = await vocabulary.load(db)
                url = await _worker_url_or_offline()
                if url:
                    await transcription.check_worker(url)
                for part_id, path in await _pending_parts(recording_id):
                    url = await _worker_url_or_offline()  # the tunnel address may change mid-way
                    data = await storage.get_bytes(path)
                    result = await transcription.transcribe_part(
                        data, f".{ext}", url, key=f"{part_id}:{language}", language=language, vocabulary=words
                    )
                    del data
                    async with get_sessionmaker()() as db:
                        part = await db.get(RecordingPart, part_id)
                        if part is not None:
                            part.transcript_text = result.text
                            part.transcript_segments = result.segments
                            await db.commit()
        except transcription.TranscriptionError as exc:
            log.warning("transcript failed: %s", exc, extra={"recording_id": str(recording_id)})
            error = exc.user_message
        except Exception:
            log.exception("transcript failed", extra={"recording_id": str(recording_id)})
            error = transcription.FAILED_MESSAGE
        async with get_sessionmaker()() as db:
            recording = (await db.execute(select(Recording).where(Recording.id == recording_id))).scalar_one_or_none()
            if recording is not None:
                if error is None:
                    texts = await db.execute(
                        select(RecordingPart.transcript_text)
                        .where(RecordingPart.recording_id == recording_id, RecordingPart.status == "verified")
                        .order_by(RecordingPart.part_number)
                    )
                    joined = " ".join(t for (t,) in texts.all() if t).strip()
                    recording.transcript_text = joined or "(no speech detected)"
                    recording.transcript_status = "ready"
                    recording.transcript_error = None
                    await audit.log(
                        db, "recording.transcript", actor=actor_id, target_type="recording", target_id=recording.id
                    )
                    meeting = await db.get(Meeting, recording.meeting_id)
                    notifications.notify(
                        db, [actor_id], "transcript",
                        f"The transcript of \"{meeting.title if meeting else 'a meeting'}\" is ready.",
                        f"/recordings/{recording.id}",
                    )
                else:
                    recording.transcript_status = "failed"
                    recording.transcript_error = error
                await db.commit()
    finally:
        # Only now: until the result is saved, a poll must still see this job as running.
        if _transcribing.get(recording_id) is owner:
            del _transcribing[recording_id]


_LINE_EXTRAS = ("language", "confidence", "edited")


def timeline(parts: list[RecordingPart], speakers: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Every timed line of the transcript, placed on the whole recording's timeline: `part` and
    `start` say where the player has to go, `at` is the time shown (seconds from the start of
    the recording - parts play back to back), `index` is the line's place inside its part (used
    to save a hand correction). `end_at`, `speaker`, `language`, `confidence` and `edited` are
    there when known."""
    lines: list[dict[str, Any]] = []
    offset = 0.0
    for part in sorted((p for p in parts if p.status == "verified"), key=lambda p: p.part_number):
        for index, seg in enumerate(part.transcript_segments or []):
            if not seg.get("text"):
                continue  # a line cleared by hand
            line: dict[str, Any] = {"part": part.part_number, "index": index, "start": seg["start"],
                                    "at": round(offset + seg["start"], 2), "text": seg["text"]}
            if isinstance(seg.get("end"), int | float):
                line["end_at"] = round(offset + seg["end"], 2)
            line.update({k: seg[k] for k in _LINE_EXTRAS if k in seg})
            lines.append(line)
        offset += (part.duration_ms or 0) / 1000
    if speakers:
        tt.assign_speakers(lines, speakers)
    return lines


async def _parts_progress(db: AsyncSession, recording_id: uuid.UUID) -> tuple[int, int]:
    rows = await db.execute(
        select(RecordingPart.transcript_text).where(
            RecordingPart.recording_id == recording_id, RecordingPart.status == "verified"
        )
    )
    texts = [t for (t,) in rows.all()]
    return sum(1 for t in texts if t is not None), len(texts)


class TranscriptRequest(BaseModel):
    language: Literal["auto", "bn", "en"] = "auto"


@router.post("/recordings/{recording_id}/transcript", response_model=None)
async def generate_transcript(
    recording_id: uuid.UUID,
    body: TranscriptRequest | None = None,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
    storage: Storage = Depends(get_storage),
) -> Response:
    """Host/admin only. Starts free, open-source transcription of the verified parts, in order,
    in the background; a failed or interrupted run resumes where it stopped, while pressing it
    again on a finished transcript starts afresh. The page polls GET for progress."""
    ratelimit.enforce(f"transcribe:{user.id}", 6, 3600)
    recording, _, _ = await perm.load_recording_for(db, user, recording_id, "transcribe")
    if recording.status not in ("ready", "partial"):
        return _json_error(409, "no_recording")
    if recording.id in _transcribing:
        return JSONResponse({"status": "processing"}, status_code=202)
    owner = _claim(recording.id)
    try:
        language_changed = body is not None and body.language != recording.transcript_language
        if body is not None:
            recording.transcript_language = body.language
        if recording.transcript_status == "ready" or language_changed:
            for part in recording.parts:
                part.transcript_text = None  # pressed again on a finished transcript: start afresh
                part.transcript_segments = None
            recording.transcript_edited_at = None
            recording.transcript_edited_by = None
        recording.transcript_status = "processing"
        recording.transcript_error = None
        await db.commit()
    except BaseException:
        _transcribing.pop(recording.id, None)
        raise
    _launch(recording, user.id, storage, owner)  # only now, so the job sees the committed state
    return JSONResponse({"status": "processing"}, status_code=202)


@router.get("/recordings/{recording_id}/transcript", response_model=None)
async def get_transcript(
    recording_id: uuid.UUID,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
    storage: Storage = Depends(get_storage),
) -> Response:
    # Look at the running jobs BEFORE reading the row: a job removes itself only after saving
    # its result, so "not running" here guarantees the read below already sees that result.
    running = recording_id in _transcribing
    recording, _, _ = await perm.load_recording_for(db, user, recording_id, "transcribe")
    status = recording.transcript_status
    if status == "processing" and not running:
        if worker_registry.worker_configured():
            # The job was cut short (Render slept or redeployed): carry on from the saved parts.
            _launch(recording, user.id, storage, _claim(recording.id))
        else:
            # Built-in model: a lost job may mean it ran out of memory - do not loop on it.
            recording.transcript_status = status = "failed"
            recording.transcript_error = transcription.FAILED_MESSAGE
            await db.commit()
    done, total = await _parts_progress(db, recording_id)
    return JSONResponse(
        {
            "status": status,
            "text": recording.transcript_text if status == "ready" else None,
            "segments": timeline(recording.parts, recording.speaker_timeline) if status == "ready" else [],
            "edited": recording.transcript_edited_at is not None,
            "error": recording.transcript_error if status == "failed" else None,
            "parts_done": done,
            "parts_total": total,
            "language": recording.transcript_language,
        }
    )


class TranscriptEdits(BaseModel):
    edits: list[dict[str, Any]] = Field(min_length=1, max_length=tt.MAX_EDITS)


@router.patch("/recordings/{recording_id}/transcript", response_model=None)
async def edit_transcript(
    request: Request,
    recording_id: uuid.UUID,
    body: TranscriptEdits,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Saves hand corrections to transcript lines ({part, index, text}). The speech model's own
    words are kept on each changed line, the whole text and summary follow the corrections."""
    ratelimit.enforce(f"transcript_edit:{user.id}", 60, 3600)
    recording, _, _ = await perm.load_recording_for(db, user, recording_id, "transcribe")
    if recording.transcript_status != "ready" or recording_id in _transcribing:
        return _json_error(409, "no_transcript")
    by_number = {p.part_number: p for p in recording.parts if p.status == "verified"}
    # Copies: SQLAlchemy only notices a JSON change when the column gets a new value.
    copies = {n: [dict(seg) for seg in (p.transcript_segments or [])] for n, p in by_number.items()}
    try:
        changed = tt.apply_edits(copies, body.edits)
    except tt.EditError as exc:
        return JSONResponse({"error": "bad_edit", "detail": str(exc)}, status_code=422)
    if changed:
        for n in changed:
            by_number[n].transcript_segments = copies[n]
            by_number[n].transcript_text = tt.part_text(copies[n])
        joined = " ".join(
            by_number[n].transcript_text or "" for n in sorted(by_number) if by_number[n].transcript_text
        ).strip()
        recording.transcript_text = joined or "(no speech detected)"
        recording.transcript_edited_at = utcnow()
        recording.transcript_edited_by = user.id
        await audit.log(
            db, "recording.transcript_edit", actor=user.id, target_type="recording", target_id=recording.id,
            request=request, details={"lines": len(body.edits)},
        )
        await db.commit()
    return JSONResponse({"ok": True, "changed": len(changed)})


@router.get("/recordings/{recording_id}/insights", response_model=None)
async def get_insights(
    recording_id: uuid.UUID,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Agenda, key points, decisions and action items picked out of the finished transcript.
    Same access as the transcript itself (host/admin)."""
    recording, _, _ = await perm.load_recording_for(db, user, recording_id, "transcribe")
    if recording.transcript_status != "ready" or not recording.transcript_text:
        return _json_error(409, "no_transcript")
    return JSONResponse(insights.extract_insights(recording.transcript_text).as_dict())


@router.get("/recordings/{recording_id}/minutes", response_model=None)
async def meeting_minutes(
    request: Request,
    recording_id: uuid.UUID,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Printable meeting minutes: who came, the agenda, the summary and the timed transcript on
    one page ("Print / save as PDF" in the browser). Same access as the transcript (host/admin)."""
    recording, meeting, _ = await perm.load_recording_for(db, user, recording_id, "transcribe")
    ready = recording.transcript_status == "ready" and bool(recording.transcript_text)
    visits = (await db.execute(select(Attendance).where(Attendance.meeting_id == meeting.id))).scalars().all()
    attendees = [{"name": r.name, "kind": r.kind, "minutes": r.minutes} for r in collab.attendance_summary(list(visits))]
    invited = sorted((m.user.display_name for m in meeting.members if m.user is not None), key=str.casefold)
    agenda = (
        await db.execute(select(AgendaItem).where(AgendaItem.meeting_id == meeting.id).order_by(AgendaItem.position))
    ).scalars().all()
    lines = timeline(recording.parts, recording.speaker_timeline) if ready else []
    await audit.log(db, "recording.minutes", actor=user.id, target_type="recording", target_id=recording.id,
                    request=request)
    await db.commit()
    return templates.TemplateResponse(
        request,
        "minutes.html",
        {
            "recording": recording,
            "meeting": meeting,
            "attendees": attendees,
            "invited": invited,
            "agenda": agenda,
            "summary": insights.extract_insights(recording.transcript_text or "") if ready else None,
            "lines": lines,
            "plain_text": recording.transcript_text if ready and not lines else "",
            "generated_at": utcnow(),
        },
    )


async def _delete_recording_files(storage: Storage, recording: Recording) -> list[str]:
    """Removes the recording's files from storage and marks it deleted (the row stays for the
    audit trail). Returns the removed paths."""
    paths = [p.storage_path for p in recording.parts]
    try:
        await storage.delete(paths)
    except (StorageError, OSError) as exc:
        raise HTTPException(status_code=503, detail="Storage is not available right now.") from exc
    recording.parts.clear()
    recording.status = "deleted"
    recording.total_bytes = 0
    return paths


@router.post("/admin/recordings/cleanup", response_model=None)
async def cleanup_old_recordings(
    request: Request,
    admin: User = Depends(admin_user),
    db: AsyncSession = Depends(get_db),
    storage: Storage = Depends(get_storage),
) -> Response:
    """Admin only, after a confirmation: deletes recordings older than the retention period, to
    keep the free storage from filling up. There is no free scheduler, so it is a button."""
    expired = (await db.execute(meeting_svc.expired_recordings_stmt().limit(200))).scalars().all()
    freed = 0
    for recording in expired:
        freed += recording.total_bytes or 0
        await _delete_recording_files(storage, recording)
    await audit.log(
        db, "recording.retention_cleanup", actor=admin.id, request=request,
        details={"recordings": len(expired), "bytes": freed, "days": get_settings().recording_retention_days},
    )
    await db.commit()
    return RedirectResponse("/?cleaned=" + str(len(expired)), status_code=303)


@router.delete("/recordings/{recording_id}", response_model=None)
async def recording_delete(
    request: Request,
    recording_id: uuid.UUID,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
    storage: Storage = Depends(get_storage),
) -> Response:
    recording, _, _ = await perm.load_recording_for(db, user, recording_id, "delete_recording")
    paths = await _delete_recording_files(storage, recording)
    await audit.log(
        db, "recording.delete", actor=user.id, target_type="recording", target_id=recording.id, request=request,
        details={"files": len(paths)},
    )
    await db.commit()
    return Response(status_code=204, headers={"HX-Redirect": "/recordings"})

