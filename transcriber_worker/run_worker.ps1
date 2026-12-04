# Starts the transcription worker on this Windows PC and makes it reachable from the internet
# through a free Cloudflare quick tunnel (no account, no router ports opened).
#
#   powershell -ExecutionPolicy Bypass -File run_worker.ps1 -AppUrl https://<your-app>.onrender.com
#
# Needs Python 3.12 and cloudflared (https://github.com/cloudflare/cloudflared/releases) on PATH
# or next to this script. Render needs TRANSCRIPTION_WORKER_TOKEN = the token in worker_token.txt
# (created on the first run). With -AppUrl the worker tells the app its tunnel address by itself,
# also after every restart - without it, copy the printed https://....trycloudflare.com address
# into Render as TRANSCRIPTION_WORKER_URL each time the tunnel starts.
param(
    [string]$AppUrl = "",
    [string]$Model = "IamSanjid/tugstugi_bengaliai-regional-asr_whisper-medium-ct2",
    [string]$EnglishModel = "base",  # spots English sentences and writes them in English; "small" = more accurate
    [int]$Port = 7860,
    [int]$Threads = 0,
    [int]$BeamSize = 5,     # 1 = ~20-40% faster but slightly less accurate
    [int]$BatchSize = 4,    # 0 = one chunk at a time: slower, but uses less memory
    [string]$CacheDir = "", # where models are downloaded; empty = the user's default (on C:)
    [string]$TempDir = "",  # where uploaded parts wait; empty = the system temp folder
    [int]$MetricsPort = 20241
)
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

if (-not (Test-Path ".venv")) { py -3.12 -m venv .venv }
.\.venv\Scripts\python -m pip install --disable-pip-version-check -q -r requirements.txt

$tokenFile = Join-Path $PSScriptRoot "worker_token.txt"
if (-not (Test-Path $tokenFile)) {
    .\.venv\Scripts\python -c "import secrets; print(secrets.token_urlsafe(48))" | Out-File -Encoding ascii $tokenFile
}
$env:WORKER_TOKEN = (Get-Content $tokenFile -Raw).Trim()
$env:WHISPER_MODEL = $Model
$env:WHISPER_ENGLISH_MODEL = $EnglishModel
if ($CacheDir) { $env:HF_HOME = $CacheDir }
if ($TempDir) { $env:WORKER_TMP = $TempDir }
if ($Threads -le 0) { $Threads = [Math]::Max(1, [int][Math]::Floor([Environment]::ProcessorCount / 2)) }
$env:CPU_THREADS = "$Threads"
$env:WHISPER_BEAM_SIZE = "$BeamSize"
$env:WHISPER_BATCH_SIZE = "$BatchSize"
$env:APP_URL = $AppUrl
$env:TUNNEL_METRICS_URL = "http://127.0.0.1:$MetricsPort"

$cloudflared = if (Test-Path ".\cloudflared.exe") { ".\cloudflared.exe" } else { "cloudflared" }
# Only this PC can reach the worker directly; the outside world comes in through the tunnel.
$worker = Start-Process ".\.venv\Scripts\python.exe" -ArgumentList "-m", "uvicorn", "worker:app", "--host", "127.0.0.1", "--port", "$Port" -PassThru -NoNewWindow
Write-Host "Worker started with model $Model ($Threads threads, beam $BeamSize, batch $BatchSize). Token: $tokenFile"
if ($AppUrl) {
    Write-Host "The tunnel address will be reported to $AppUrl automatically."
} else {
    Write-Host "No -AppUrl given: copy the https://....trycloudflare.com address below into Render."
}
Write-Host "Press Ctrl+C to stop."
try {
    & $cloudflared tunnel --no-autoupdate --metrics "127.0.0.1:$MetricsPort" --url "http://127.0.0.1:$Port"
}
finally {
    Stop-Process -Id $worker.Id -ErrorAction SilentlyContinue
}
