# Transcription worker

Turns meeting recordings into Bangla text for the meeting platform, for free. It runs an
open-source speech model that is too big for the app's Render free plan (512 MB), on any PC
with about 2 GB of free RAM, for example an office PC that stays on.

## Accuracy (25 Bangla test clips, Google FLEURS)

| Model | Word errors | Character errors |
|---|---|---|
| `tiny` (built into the app, no worker) | 110% | 97% |
| Whisper `large-v3` | 70% | 31.5% |
| **Bangla fine-tune (default here)** | **19.6%** | **4.6%** |

English spoken in the meeting comes out phonetically in Bangla script ("গুড মর্নিং"), which
Bangla readers can follow. Re-run the comparison on your own audio with
`python -m scripts.eval_transcription <folder of audio + .txt> --models <model ids>`.

## Start it on a Windows PC (one command)

Needs Python 3.12 and `cloudflared.exe` (free, from
https://github.com/cloudflare/cloudflared/releases) next to this file or on PATH.

    powershell -ExecutionPolicy Bypass -File run_worker.ps1 -AppUrl https://<your-app>.onrender.com

The first run creates `.venv`, downloads the model (about 1.5 GB) and writes a random token to
`worker_token.txt`. Add `-CacheDir E:\hf_cache` to keep the model off a full C: drive.

On Render, set `TRANSCRIPTION_WORKER_TOKEN` to the contents of `worker_token.txt` once. That is
all: the worker reaches the internet through a free Cloudflare tunnel (no router changes) and
reports the tunnel's address to the app by itself - also after every restart, when a free
tunnel gets a new address. Without `-AppUrl`, copy the printed `https://....trycloudflare.com`
address into Render as `TRANSCRIPTION_WORKER_URL` each time instead.

## How it works

The app uploads each 4-minute recording part (`POST /jobs`, bearer token) and gets a job id at
once, then checks `GET /jobs/{id}` every 5 seconds. No request is long-running, so the 100-second
limit of the Cloudflare tunnel does not matter. One job runs at a time; results stay in memory
for an hour. If the worker restarts mid-job, the app shows the transcript as failed and the user
presses the button again. Requests without the token are rejected; audio is deleted after use.

## Settings (environment variables)

`WORKER_TOKEN` (required), `APP_URL`, `WHISPER_MODEL` (any CTranslate2 Whisper model, default
the Bangla fine-tune), `WHISPER_LANGUAGE` (default `bn`), `WHISPER_BEAM_SIZE` (default 1;
5 gives 18.8% instead of 19.6% word errors but is ~40% slower), `WHISPER_PROMPT` (off - a hint
prompt raised word errors to 50.8% in testing), `CPU_THREADS`, `TUNNEL_METRICS_URL`.
`run_worker.ps1` sets these from its parameters. A `Dockerfile` is included for Linux hosts.

## Hardware and speed

About 2 GB of free RAM. Expect roughly 1-3 minutes of work per minute of audio on a 4-core CPU.
On a laptop with only ~1 GB free (8 GB total, browser open) Windows swapped the model to disk and
it took 12x the audio length - close other programs or use a PC with more RAM.
