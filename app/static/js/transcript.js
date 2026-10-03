// Free transcript generation on the recording page (host/admin only). The server runs
// open-source Whisper on the recording's own parts in the background; this page starts the
// job and polls until it is done, so nothing waits on one long request.
const $ = (id) => document.getElementById(id);
const POLL_MS = 3000;

async function call(url, method) {
  const res = await fetch(url, {
    method,
    credentials: "same-origin",
    headers: {
      Accept: "application/json",
      "X-CSRF-Token": document.querySelector('meta[name="csrf-token"]').content,
    },
  });
  let data = null;
  try {
    data = await res.json();
  } catch (_) {
    /* no body */
  }
  return { ok: res.ok, data };
}

function download(text, filename) {
  const blob = new Blob([text], { type: "text/plain" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  a.click();
  URL.revokeObjectURL(url);
}

function init() {
  const cfgEl = $("transcript-config");
  if (!cfgEl) return;
  const cfg = JSON.parse(cfgEl.textContent);
  const btn = $("btn-generate-transcript");
  const status = $("transcript-status");
  const setStatus = (text) => {
    if (status) status.textContent = text;
  };

  function showResult(text) {
    setStatus("");
    const textEl = $("transcript-text");
    if (textEl) textEl.textContent = text;
    $("transcript-result")?.classList.remove("d-none");
    btn?.classList.add("d-none");
  }

  function fail() {
    if (btn) btn.disabled = false;
    setStatus("Could not generate the transcript. Please try again.");
  }

  async function poll() {
    const { ok, data } = await call(cfg.url, "GET");
    if (!ok || !data) return fail();
    if (data.status === "ready") return showResult(data.text);
    if (data.status === "failed") return fail();
    setStatus("Transcribing - this can take a few minutes, you can leave this page open…");
    setTimeout(poll, POLL_MS);
  }

  async function start() {
    if (btn) btn.disabled = true;
    setStatus("Starting…");
    const { ok } = await call(cfg.url, "POST");
    if (!ok) return fail();
    poll();
  }

  btn?.addEventListener("click", start);
  $("btn-download-transcript")?.addEventListener("click", () => {
    download($("transcript-text")?.textContent || "", `transcript-${cfg.recordingId}.txt`);
  });
  if (cfg.status === "processing") {
    if (btn) btn.disabled = true;
    poll();
  }
}

if (typeof document !== "undefined") init();
