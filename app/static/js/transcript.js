// Free transcript generation on the recording page (host/admin only). The server transcribes
// the recording's parts in the background; this page starts the job and polls until it is
// done, so nothing waits on one long request. The poll also keeps Render's free instance awake.
const $ = (id) => document.getElementById(id);
const POLL_MS = 5000;
const HIDDEN_POLL_MS = 30000; // a background tab still polls, slower, so the server stays awake
const MAX_POLL_FAILURES = 8; // network blips while Render wakes up or redeploys: about 2 minutes
let latestSummary = ""; // read by the one "Download summary" handler, so a regenerate never adds a second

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
  return { ok: res.ok, status: res.status, data };
}

// "Weekly sync" + 2026-10-26 -> "Weekly-sync-2026-10-26"; keeps Bangla letters.
export function fileStem(title, date) {
  const slug = (title || "")
    .normalize("NFC")
    .replace(/[^\p{L}\p{M}\p{N}]+/gu, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 60);
  return [slug || "meeting", date].filter(Boolean).join("-");
}

function download(text, filename) {
  // The byte-order mark makes older Notepad and Office open Bangla UTF-8 text correctly.
  const blob = new Blob(["﻿", text], { type: "text/plain;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000); // revoking at once can cancel the download
}

export function progressText(data, startedAt, now) {
  const minutes = Math.floor((now - startedAt) / 60000);
  const elapsed = minutes >= 1 ? ` · ${minutes} min so far` : "";
  const parts =
    data && data.parts_total > 1
      ? ` part ${Math.min(data.parts_done + 1, data.parts_total)} of ${data.parts_total}`
      : "";
  return `Transcribing${parts}${elapsed} - please keep this page open until it finishes…`;
}

// 65.4 -> "1:05", 3725 -> "1:02:05"
export function clock(seconds) {
  const total = Math.max(0, Math.floor(seconds));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = String(total % 60).padStart(2, "0");
  return h ? `${h}:${String(m).padStart(2, "0")}:${s}` : `${m}:${s}`;
}

export function timedText(segments) {
  return segments.map((seg) => `[${clock(seg.at)}] ${seg.text}`).join("\n");
}

/** Shows the transcript as lines, each with its time: clicking the time plays the recording
 * from there (the player listens for "player:seek"). Returns false when there are no times. */
export function renderTimeline(segments) {
  const box = $("transcript-lines");
  if (!box || !segments || !segments.length) return false;
  box.replaceChildren();
  for (const seg of segments) {
    const line = document.createElement("p");
    line.className = "ts-line";
    const jump = document.createElement("button");
    jump.type = "button";
    jump.className = "ts-jump";
    jump.textContent = clock(seg.at);
    jump.setAttribute("aria-label", `Play from ${clock(seg.at)}`);
    jump.dataset.part = String(seg.part);
    jump.dataset.start = String(seg.start);
    const text = document.createElement("span");
    text.textContent = seg.text;
    line.append(jump, text);
    box.append(line);
  }
  box.classList.remove("d-none");
  $("transcript-text")?.classList.add("d-none"); // still holds the plain text for "Copy transcript"
  return true;
}

const INSIGHT_SECTIONS = [
  ["action_items", "Action items"],
  ["decisions", "Decisions"],
  ["agenda", "Agenda"],
  ["key_points", "Key points"],
];

// Action items arrive as {text, owner, due}; the other sections as plain strings.
const itemText = (item) => (typeof item === "string" ? item : item.text);

function itemMeta(item) {
  if (typeof item === "string") return "";
  const parts = [];
  if (item.owner) parts.push(`Owner: ${item.owner}`);
  if (item.due) parts.push(`Due: ${item.due}`);
  return parts.join(" · ");
}

export function renderInsights(data) {
  const body = $("insights-body");
  if (!body) return;
  body.replaceChildren();
  let any = false;
  for (const [key, title] of INSIGHT_SECTIONS) {
    const items = data[key] || [];
    if (!items.length) continue;
    any = true;
    const h = document.createElement("h3");
    h.className = "fs-6 mt-3";
    h.textContent = title;
    const ul = document.createElement("ul");
    for (const item of items) {
      const li = document.createElement("li");
      li.textContent = itemText(item);
      const meta = itemMeta(item);
      if (meta) {
        const small = document.createElement("div");
        small.className = "insight-meta";
        small.textContent = meta;
        li.append(small);
      }
      ul.append(li);
    }
    body.append(h, ul);
  }
  if (!any) {
    const p = document.createElement("p");
    p.className = "text-secondary small mb-0";
    p.textContent =
      "Nothing could be picked out - the recording may be mostly silence, or no agenda, decision or task phrases were said.";
    body.append(p);
  }
  return any;
}

export function insightsAsText(data, title) {
  const lines = [title, ""];
  for (const [key, heading] of INSIGHT_SECTIONS) {
    const items = data[key] || [];
    if (!items.length) continue;
    lines.push(heading);
    for (const item of items) {
      const meta = itemMeta(item);
      lines.push(`- ${itemText(item)}${meta ? ` (${meta})` : ""}`);
    }
    lines.push("");
  }
  return lines.join("\n");
}

export function insightsStatus(data) {
  const tasks = (data.action_items || []).length;
  const decisions = (data.decisions || []).length;
  return `Summary ready: ${tasks} action item${tasks === 1 ? "" : "s"}, ${decisions} decision${decisions === 1 ? "" : "s"}.`;
}

async function loadInsights(cfg) {
  $("insights-card")?.classList.remove("d-none");
  const status = $("insights-status");
  let result;
  try {
    result = await call(cfg.insightsUrl, "GET");
  } catch (_) {
    result = { ok: false };
  }
  if (!result.ok || !result.data) {
    if (status) status.textContent = "The summary could not be loaded. Refresh the page to try again.";
    return;
  }
  const data = result.data;
  const any = renderInsights(data);
  if (status) status.textContent = any ? insightsStatus(data) : "";
  if (!any) return;
  const heading = `Meeting summary - ${cfg.title}${cfg.meta ? `\n${cfg.meta}` : ""}`;
  const text = insightsAsText(data, heading);
  const area = $("summary-text");
  if (area) area.value = text;
  $("summary-actions")?.classList.remove("d-none");
  latestSummary = text;
}


function init() {
  const cfgEl = $("transcript-config");
  if (!cfgEl) return;
  const cfg = JSON.parse(cfgEl.textContent);
  const btn = $("btn-generate-transcript");
  const status = $("transcript-status");
  const spinner = $("transcript-spinner");
  let startedAt = Date.now();
  let failures = 0;

  const setStatus = (text, isError = false) => {
    if (!status) return;
    if (status.textContent !== text) status.textContent = text; // no re-announcing the same words
    status.classList.toggle("text-danger", isError);
    status.classList.toggle("text-secondary", !isError);
  };
  const busy = (on) => {
    spinner?.classList.toggle("d-none", !on);
    if (btn) btn.disabled = on;
  };

  let segments = [];

  function showResult(text, timed) {
    busy(false);
    const textEl = $("transcript-text");
    if (textEl) textEl.textContent = text;
    segments = timed || [];
    renderTimeline(segments);
    $("transcript-result")?.classList.remove("d-none");
    $("transcript-controls")?.classList.add("d-none");
    loadInsights(cfg);
  }

  function fail(message) {
    busy(false);
    if (btn?.lastChild) btn.lastChild.textContent = "Try again";
    setStatus(message || "Could not generate the transcript. Please try again.", true);
  }

  function schedule() {
    setTimeout(poll, document.hidden ? HIDDEN_POLL_MS : POLL_MS);
  }

  async function poll() {
    let result;
    try {
      result = await call(cfg.url, "GET");
    } catch (_) {
      result = { ok: false, status: 0 };
    }
    if (!result.ok || !result.data) {
      // The job keeps running on the server; a dropped connection or a waking server is not a failure.
      failures += 1;
      if (failures > MAX_POLL_FAILURES) {
        return fail("Lost contact with the server. Refresh the page to check on the transcript.");
      }
      setStatus("Reconnecting to the server…");
      return schedule();
    }
    failures = 0;
    const data = result.data;
    if (data.status === "ready") return showResult(data.text, data.segments);
    if (data.status === "failed") return fail(data.error);
    setStatus(progressText(data, startedAt, Date.now()));
    schedule();
  }

  async function start() {
    busy(true);
    startedAt = Date.now();
    setStatus("Starting…");
    let result;
    try {
      result = await call(cfg.url, "POST");
    } catch (_) {
      result = { ok: false, status: 0 };
    }
    if (result.status === 429) return fail("Too many attempts in the last hour. Please try again later.");
    if (!result.ok) return fail();
    poll();
  }

  btn?.addEventListener("click", start);
  $("btn-download-summary")?.addEventListener("click", () => {
    if (latestSummary) download(latestSummary, `${fileStem(cfg.title, cfg.date)}-summary.txt`);
  });
  // A finished transcript can be made again (e.g. after the worker got a better model).
  $("btn-regenerate-transcript")?.addEventListener("click", (e) => {
    if (!window.confirm(e.currentTarget.dataset.confirmText)) return;
    $("transcript-result")?.classList.add("d-none");
    $("insights-card")?.classList.add("d-none");
    $("transcript-controls")?.classList.remove("d-none");
    start();
  });
  $("btn-download-transcript")?.addEventListener("click", () => {
    const body = segments.length ? timedText(segments) : $("transcript-text")?.textContent || "";
    const header = `${cfg.title}${cfg.meta ? `\n${cfg.meta}` : ""}\n\n`;
    download(header + body, `${fileStem(cfg.title, cfg.date)}-transcript.txt`);
  });
  $("btn-expand-transcript")?.addEventListener("click", (e) => {
    const expanded = $("transcript-text")?.classList.toggle("expanded");
    $("transcript-lines")?.classList.toggle("expanded", expanded);
    const label = e.currentTarget.querySelector(".lbl");
    if (label) label.textContent = expanded ? "Show less" : "Show full transcript";
  });
  $("transcript-lines")?.addEventListener("click", (e) => {
    const jump = e.target.closest(".ts-jump");
    if (!jump) return;
    document.dispatchEvent(
      new CustomEvent("player:seek", { detail: { part: Number(jump.dataset.part), start: Number(jump.dataset.start) } }),
    );
    $("player")?.scrollIntoView({ behavior: "smooth", block: "center" });
  });
  if (cfg.status === "ready") {
    loadInsights(cfg);
    // The page shows the plain text at once; the timed lines come with one extra request.
    call(cfg.url, "GET")
      .then(({ ok, data }) => {
        if (ok && data && data.segments) {
          segments = data.segments;
          renderTimeline(segments);
        }
      })
      .catch(() => {});
  }
  if (cfg.status === "processing") {
    busy(true);
    poll();
  }
}

if (typeof document !== "undefined" && document.getElementById) init();
