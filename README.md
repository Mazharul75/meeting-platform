# Company Meetings

A private web platform for company meetings: staff schedule online meetings, guests join with an
expiring link, and recordings are saved in parts straight from the browser into a private bucket and
played back inside the platform.

**Stack:** Python 3.12, FastAPI, Jinja2 + HTMX + Bootstrap 5.3 (all served from this server, no CDNs),
SQLAlchemy (async) + Alembic, Supabase Postgres and private Storage, LiveKit (online video room with
end-to-end encryption), faster-whisper (transcripts, optionally on a separate worker PC).

## What is included

- Invite-only accounts (admin creates staff), Argon2id passwords, lockout, server-side sessions, CSRF
- Meetings: schedule, invite staff, cancel, calendar (.ics) download, guest links (hashed, expiring, revocable)
- Device-test lobby (camera and microphone check)
- Recording engine: 4-minute parts, crash-safe local copy, automatic retrying upload, recovery after refresh
- Recordings library, playback across parts, host/admin download, delete, audit log, storage meter
- Online room: chat, raise hand, reactions, screen share, host mute/remove, lock, guest waiting room,
  polls, agenda, shared notes, attendance (CSV), connection quality, keyboard shortcuts
- Repeating meetings, calendar page, "Meet now", in-app notifications and optional email (with .ics)
- Transcripts for Bangla, English and mixed speech (worker), speaker names, hand corrections,
  Banglish view, search, captions, .srt/.vtt subtitles, rule-based summary and printable minutes
- My account: name, time zone, email switch, password change, signed-in devices
- Optional two-step sign-in with an authenticator app (RFC 6238 codes, QR set-up, one-time recovery codes)
- "Forgot password" links by email (one-time, 30 minutes, signs out every device)
- Admin: accounts, usage numbers (with CSV), transcript vocabulary, system status (with a test email),
  audit log with CSV export

## Local development

```bash
python -m venv .venv
.venv\Scripts\activate            # macOS/Linux: source .venv/bin/activate
pip install -r requirements-dev.txt
copy .env.example .env             # then edit .env (see below)
```

For a quick local run without Supabase put this in `.env`:

```
APP_ENV=dev
SECRET_KEY=<64 random characters>
DATABASE_URL=sqlite+aiosqlite:///./dev.db
```

```bash
python -m alembic upgrade head
python -m scripts.create_admin
python -m uvicorn app.main:app --reload
```

Open http://localhost:8000. Recordings are stored in `.dev_storage/` when Supabase is not configured.
The recorder test page is at `/dev/recorder-test?meeting=<meeting id>`.

## Tests

```bash
ruff check .
mypy app scripts
bandit -q -r app scripts -c pyproject.toml
pip-audit -r requirements.txt
pytest tests/unit tests/integration          # backend
node --test --test-force-exit tests/js/*.mjs   # browser modules (recorder, room, transcript...)
pytest tests/e2e                              # real browser (needs Edge, Chrome, or: playwright install chromium)
```

## Configuration

All settings come from environment variables (see `.env.example`). Never commit real values.
In production the app refuses to start when `SECRET_KEY`, `MASTER_KEY`, `DATABASE_URL`, the Supabase
settings or an `https://` `APP_BASE_URL` are missing.

`SECRET_KEY` also encrypts the two-step sign-in secrets. Changing it stops existing authenticator
codes and recovery codes from working; an admin can then turn two-step sign-in off for each person
(Administration, Accounts) so they can set it up again.

## Deployment

See the deployment steps shared with the project owner; the Render blueprint is `render.yaml`.
