"""End-to-end fixtures: a real server (SQLite + local storage) and a real Chromium-family browser
with a fake camera and microphone. Uses Microsoft Edge/Chrome already on the machine, or the
Playwright Chromium if installed."""
from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

playwright_sync = pytest.importorskip("playwright.sync_api")

ROOT = Path(__file__).resolve().parents[2]
ADMIN = ("admin@e2e.test", "admin-password-123")
HOST = ("host@e2e.test", "host-password-123")
STAFF = ("staff@e2e.test", "staff-password-123")

SEED = """
import asyncio
from app.db import get_engine, get_sessionmaker
from app.models import User
from app.security.passwords import hash_password
async def main():
    async with get_sessionmaker()() as s:
        for email, name, role, pw in [
            ("admin@e2e.test", "Ada Admin", "admin", "admin-password-123"),
            ("host@e2e.test", "Hana Host", "member", "host-password-123"),
            ("staff@e2e.test", "Sam Staff", "member", "staff-password-123"),
        ]:
            s.add(User(email=email, display_name=name, password_hash=hash_password(pw), role=role, timezone="Asia/Dhaka"))
        await s.commit()
    await get_engine().dispose()
asyncio.run(main())
"""


SERVER_STATE: dict = {}

SEED_RECORDING = r"""
import asyncio, sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from sqlalchemy import select
from app.db import get_engine, get_sessionmaker
from app.models import Meeting, MeetingMember, Recording, RecordingPart, User
from app.services.storage import part_path

async def main():
    title, transcript = sys.argv[1], Path(sys.argv[2]).read_text(encoding="utf-8")
    async with get_sessionmaker()() as s:
        users = {u.email: u for u in (await s.execute(select(User))).scalars()}
        host, staff = users["host@e2e.test"], users["staff@e2e.test"]
        start = datetime.now(UTC) - timedelta(hours=2)
        m = Meeting(title=title, description="", mode="online", scheduled_start=start,
                    scheduled_end=start + timedelta(hours=1), timezone="Asia/Dhaka", host_id=host.id, status="ended")
        m.members.append(MeetingMember(user_id=host.id, role="host"))
        m.members.append(MeetingMember(user_id=staff.id, role="member"))
        s.add(m)
        await s.flush()
        r = Recording(meeting_id=m.id, status="ready", mime_type="video/webm", part_seconds=240, parts_expected=1,
                      total_bytes=1000, total_duration_ms=60000, created_by=host.id, consent_at=start,
                      finished_at=start + timedelta(minutes=55),
                      transcript_status="ready" if transcript else "none", transcript_text=transcript or None,
                      # who spoke when: Hana and Sam take turns, one sentence (5 s) each
                      speaker_timeline=[{"name": "Hana Host" if i % 2 == 0 else "Sam Staff", "start": i * 5.0,
                                         "end": i * 5.0 + 4.5} for i in range(40)])
        s.add(r)
        await s.flush()
        path = part_path(m.id, r.id, 1, r.mime_type)
        s.add(RecordingPart(recording_id=r.id, part_number=1, storage_path=path, size_bytes=1000, duration_ms=60000,
                            status="verified", uploaded_at=start, transcript_text=transcript or None,
                            transcript_segments=[{"start": i * 5.0, "end": i * 5.0 + 4.0, "text": t.strip() + "।",
                                                  "confidence": 0.3 if i == 1 else 0.9}
                                                 for i, t in enumerate(transcript.split("।")) if t.strip()] or None))
        target = Path(".dev_storage") / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"x" * 1000)
        await s.commit()
        print(r.id)
    await get_engine().dispose()
asyncio.run(main())
"""


@pytest.fixture
def seed_recording(server):
    """seed_recording(title, transcript="") -> recording id: a finished recording hosted by HOST
    with STAFF invited. An empty transcript means none has been made yet."""
    return _seed_recording


def _seed_recording(title: str, transcript: str = "") -> str:
    work = SERVER_STATE["work"]
    text_file = work / f"{title[:20].replace(' ', '_')}.txt"
    text_file.write_text(transcript, encoding="utf-8")
    out = subprocess.run([sys.executable, "-c", SEED_RECORDING, title, str(text_file)], cwd=work,
                         env=SERVER_STATE["env"], check=True, capture_output=True, text=True)
    return out.stdout.strip().splitlines()[-1]


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="session")
def server(tmp_path_factory):
    work = tmp_path_factory.mktemp("e2e")
    port = _free_port()
    env = {
        **os.environ,
        "APP_ENV": "dev",
        "SECRET_KEY": "e2e-secret-" + "k" * 50,
        "MASTER_KEY": "e2e-master-" + "m" * 50,
        "DATABASE_URL": f"sqlite+aiosqlite:///{(work / 'e2e.db').as_posix()}",
        "APP_BASE_URL": f"http://127.0.0.1:{port}",
        "STORAGE_BACKEND": "local",
        "SUPABASE_URL": "",
        "SUPABASE_SERVICE_KEY": "",
        "PART_SECONDS": "6",
        "LOGIN_RATE_PER_MINUTE": "1000",
        "TIMESLICE_MS": "1000",
        "PYTHONPATH": str(ROOT),
        # A worker token but no worker: transcripts show the "computer is offline" path for real.
        "TRANSCRIPTION_WORKER_TOKEN": "e2e-worker-token-" + "w" * 40,
        "TRANSCRIPTION_WORKER_URL": "",
        # Video "configured" but pointing at a closed local port: room pages, the waiting room,
        # polls and the other panels can be tested; the video itself never connects.
        "LIVEKIT_URL": "ws://127.0.0.1:9",
        "LIVEKIT_API_KEY": "e2e-key",
        "LIVEKIT_API_SECRET": "e2e-livekit-secret-" + "s" * 30,
    }
    SERVER_STATE.update(env=env, work=work)
    py = sys.executable
    # alembic.ini lives in the project root
    subprocess.run([py, "-m", "alembic", "-c", str(ROOT / "alembic.ini"), "upgrade", "head"], cwd=ROOT, env=env,
                   check=True, capture_output=True)
    subprocess.run([py, "-c", SEED], cwd=ROOT, env=env, check=True, capture_output=True)
    proc = subprocess.Popen(
        [py, "-m", "uvicorn", "app.main:app", "--port", str(port), "--log-level", "warning"],
        cwd=work, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            if httpx.get(base + "/healthz", timeout=1).status_code == 200:
                break
        except httpx.HTTPError:
            time.sleep(0.2)
    else:
        proc.kill()
        raise RuntimeError("server did not start")
    yield base
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()


@pytest.fixture(scope="session")
def browser():
    with playwright_sync.sync_playwright() as pw:
        args = ["--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream", "--autoplay-policy=no-user-gesture-required"]
        launch = None
        for channel in ("msedge", "chrome", None):
            try:
                if channel is None and not shutil.which("chromium"):
                    launch = pw.chromium.launch(args=args)
                else:
                    launch = pw.chromium.launch(channel=channel, args=args) if channel else pw.chromium.launch(args=args)
                break
            except Exception:  # noqa: BLE001, S112
                continue
        if launch is None:
            pytest.skip("no Chromium-based browser available")
        yield launch
        launch.close()


@pytest.fixture
def new_page(browser, server):
    contexts = []

    def make(permissions=True, viewport=None, bypass_csp=True):
        ctx = browser.new_context(
            permissions=["camera", "microphone"] if permissions else [],
            viewport=viewport or {"width": 1280, "height": 800},
            accept_downloads=True,
            bypass_csp=bypass_csp,  # Playwright's own polling uses eval; CSP is checked in a dedicated test
        )
        contexts.append(ctx)
        page = ctx.new_page()
        page.set_default_timeout(20000)
        return page

    yield make
    for c in contexts:
        c.close()


def login(page, base, creds):
    page.goto(base + "/login")
    page.fill("#email", creds[0])
    page.fill("#password", creds[1])
    page.click("button[type=submit]")
    page.wait_for_url(base + "/")
