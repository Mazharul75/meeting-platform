// Free transcript generation on the recording page (host/admin only). The server transcribes
// the recording's parts in the background; this page starts the job and polls until it is
// done, so nothing waits on one long request. The poll also keeps Render's free instance awake.
import { hasBangla, toBanglish } from "./banglish.js";

const $ = (id) => document.getElementById(id);
const POLL_MS = 5000;
const HIDDEN_POLL_MS = 30000; // a background tab still polls, slower, so the server stays awake
const MAX_POLL_FAILURES = 8; // network blips while Render wakes up or redeploys: about 2 minutes
let latestSummary = ""; // read by the one "Download summary" handler, so a regenerate never adds a second

async function call(url, method, body) {
  const headers = {
    Accept: "application/json",
    "X-CSRF-Token": document.querySelector('meta[name="csrf-token"]').content,
  };
  if (body !== undefined) headers["Content-Type"] = "application/json";
  const res = await fetch(url, {
    method,
    credentials: "same-origin",
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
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

// The text as shown: Bangla script, or the same words in Latin letters ("Banglish").
export const shown = (text, latin) => (latin ? toBanglish(text) : text);

export function timedText(segments, latin = false) {
  return segments
    .map((seg) => `[${clock(seg.at)}] ${seg.speaker ? `${seg.speaker}: ` : ""}${shown(seg.text, latin)}`)
    .join("\n");
}

export const LOW_CONFIDENCE = 0.45; // same limit as the server: below it, the line is marked "check"
export const isUnsure = (seg) => typeof seg.confidence === "number" && seg.confidence < LOW_CONFIDENCE;

// When a line ends: its own end time, else where the next line starts (at most 6 s later).
export function lineEnd(segments, i) {
  const seg = segments[i];
  if (typeof seg.end_at === "number" && seg.end_at > seg.at) return seg.end_at;
  const next = segments[i + 1];
  return next && next.at > seg.at ? Math.min(next.at, seg.at + 6) : seg.at + 4;
}

// 3725.5 -> "01:02:05,500" (SubRip) or "01:02:05.500" (WebVTT)
export function stamp(seconds, sep = ",") {
  const ms = Math.max(0, Math.round(seconds * 1000));
  const h = String(Math.floor(ms / 3600000)).padStart(2, "0");
  const m = String(Math.floor((ms % 3600000) / 60000)).padStart(2, "0");
  const s = String(Math.floor((ms % 60000) / 1000)).padStart(2, "0");
  return `${h}:${m}:${s}${sep}${String(ms % 1000).padStart(3, "0")}`;
}

/** Subtitles for video players and editors: SubRip (.srt) or WebVTT (.vtt). */
export function subtitles(segments, format = "srt", latin = false) {
  const sep = format === "vtt" ? "." : ",";
  const cues = segments.map((seg, i) => {
    const who = seg.speaker ? `${seg.speaker}: ` : "";
    const range = `${stamp(seg.at, sep)} --> ${stamp(lineEnd(segments, i), sep)}`;
    const text = `${who}${shown(seg.text, latin)}`;
    return format === "vtt" ? `${range}\n${text}` : `${i + 1}\n${range}\n${text}`;
  });
  return (format === "vtt" ? "WEBVTT\n\n" : "") + cues.join("\n\n") + "\n";
}

/** Talk time per speaker, longest first: [{name, seconds, share}] (share in whole percent). */
export function talkTime(segments) {
  const totals = new Map();
  segments.forEach((seg, i) => {
    if (!seg.speaker) return;
    totals.set(seg.speaker, (totals.get(seg.speaker) || 0) + (lineEnd(segments, i) - seg.at));
  });
  const all = [...totals.values()].reduce((a, b) => a + b, 0);
  return [...totals.entries()]
    .map(([name, seconds]) => ({ name, seconds, share: all ? Math.round((seconds * 100) / all) : 0 }))
    .sort((a, b) => b.seconds - a.seconds);
}

/** The line being played: the last line of that part that started at or before `time`. */
export function lineAt(segments, part, time) {
  let found = -1;
  segments.forEach((seg, i) => {
    if (seg.part === part && seg.start <= time + 0.05) found = i;
  });
  if (found >= 0 && segments[found].part === part) {
    const end = lineEnd(segments, found) - segments[found].at + segments[found].start;
    if (time > end + 2) return -1; // in a silence after the line
  }
  return found;
}

/** Lines that contain the search words (in either script), as indexes. */
export function matchingLines(segments, query) {
  const q = (query || "").trim().toLocaleLowerCase();
  if (!q) return segments.map((_s, i) => i);
  return segments
    .map((seg, i) => [seg, i])
    .filter(([seg]) =>
      [seg.text, toBanglish(seg.text), seg.speaker || ""].some((t) => t.toLocaleLowerCase().includes(q)),
    )
    .map(([, i]) => i);
}

/** Shows the transcript as lines, each with its time: clicking the time plays the recording
 * from there (the player listens for "player:seek"). Returns false when there are no times. */
export function renderTimeline(segments, { latin = false, editing = false } = {}) {
  const box = $("transcript-lines");
  if (!box || !segments || !segments.length) return false;
  box.replaceChildren();
  segments.forEach((seg, i) => {
    const line = document.createElement("p");
    line.className = `ts-line${isUnsure(seg) ? " ts-unsure" : ""}`;
    line.dataset.i = String(i);
    const jump = document.createElement("button");
    jump.type = "button";
    jump.className = "ts-jump";
    jump.textContent = clock(seg.at);
    jump.setAttribute("aria-label", `Play from ${clock(seg.at)}`);
    jump.dataset.part = String(seg.part);
    jump.dataset.start = String(seg.start);
    line.append(jump);
    if (seg.speaker) {
      const who = document.createElement("span");
      who.className = "ts-speaker";
      who.textContent = `${seg.speaker}:`;
      line.append(who);
    }
    if (editing) {
      const input = document.createElement("textarea");
      input.className = "form-control form-control-sm ts-edit";
      input.rows = 2;
      input.value = seg.text;
      input.dataset.i = String(i);
      input.setAttribute("aria-label", `Text at ${clock(seg.at)}`);
      line.append(input);
    } else {
      const text = document.createElement("span");
      text.textContent = shown(seg.text, latin);
      if (!latin && seg.language === "en") text.lang = "en";
      line.append(text);
      if (isUnsure(seg)) {
        const flag = document.createElement("span");
        flag.className = "ts-flag";
        flag.textContent = "check";
        flag.title = "The speech model was unsure here - compare with the recording.";
        line.append(flag);
      }
      if (seg.edited) {
        const mark = document.createElement("span");
        mark.className = "ts-edited";
        mark.textContent = "edited";
        line.append(mark);
      }
    }
    box.append(line);
  });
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
  let plainText = "";
  let latin = false;
  let editing = false;
  let current = -1;

  function redraw() {
    renderTimeline(segments, { latin, editing });
    const textEl = $("transcript-text");
    if (textEl) textEl.textContent = segments.length ? timedText(segments, latin) : shown(plainText, latin);
    applyFilter();
    renderTalkTime();
    const extras = $("transcript-extras");
    extras?.classList.toggle("d-none", !segments.length);
    $("unsure-note")?.classList.toggle("d-none", !segments.some(isUnsure));
    $("btn-script")?.classList.toggle("d-none", !hasBangla(plainText));
    current = -1;
  }

  function applyFilter() {
    const query = $("transcript-find")?.value || "";
    const keep = new Set(matchingLines(segments, query));
    document.querySelectorAll("#transcript-lines .ts-line").forEach((el) => {
      el.classList.toggle("d-none", !keep.has(Number(el.dataset.i)));
    });
    const count = $("transcript-find-count");
    if (count) count.textContent = query.trim() ? `${keep.size} of ${segments.length} lines` : "";
  }

  function renderTalkTime() {
    const box = $("talk-time");
    if (!box) return;
    const rows = talkTime(segments);
    box.replaceChildren();
    $("talk-time-card")?.classList.toggle("d-none", rows.length < 1);
    for (const row of rows) {
      const li = document.createElement("li");
      li.className = "talk-row";
      const name = document.createElement("span");
      name.className = "talk-name";
      name.textContent = row.name;
      const bar = document.createElement("progress");
      bar.className = "storage-meter talk-bar";
      bar.max = 100;
      bar.value = row.share;
      bar.setAttribute("aria-label", `${row.name}: ${row.share}% of the talking`);
      const value = document.createElement("span");
      value.className = "talk-value";
      value.textContent = `${clock(row.seconds)} · ${row.share}%`;
      li.append(name, bar, value);
      box.append(li);
    }
  }

  function showResult(text, timed) {
    busy(false);
    plainText = text || "";
    segments = timed || [];
    editing = false;
    setEditing(false);
    redraw();
    $("transcript-result")?.classList.remove("d-none");
    $("transcript-controls")?.classList.add("d-none");
    loadInsights(cfg);
  }

  function setEditing(on) {
    editing = on;
    $("edit-actions")?.classList.toggle("d-none", !on);
    $("view-actions")?.classList.toggle("d-none", on);
    if (on && latin) toggleScript(); // corrections are made in the original script
  }

  function toggleScript() {
    latin = !latin;
    const btn = $("btn-script");
    const label = btn?.querySelector(".lbl");
    if (label) label.textContent = latin ? "Show Bangla script" : "Show in Latin letters (Banglish)";
    btn?.setAttribute("aria-pressed", String(latin));
    redraw();
  }

  async function saveEdits() {
    const edits = [];
    document.querySelectorAll("#transcript-lines .ts-edit").forEach((input) => {
      const seg = segments[Number(input.dataset.i)];
      const text = input.value.replace(/\s+/g, " ").trim();
      if (seg && text !== seg.text) edits.push({ part: seg.part, index: seg.index, text });
    });
    const note = $("edit-status");
    if (!edits.length) {
      setEditing(false);
      redraw();
      return;
    }
    if (note) note.textContent = "Saving…";
    let result;
    try {
      result = await call(cfg.url, "PATCH", { edits });
    } catch (_) {
      result = { ok: false };
    }
    if (!result.ok) {
      if (note) note.textContent = "Could not save the changes. Please try again.";
      return;
    }
    if (note) note.textContent = `Saved ${edits.length} change${edits.length === 1 ? "" : "s"}.`;
    const fresh = await call(cfg.url, "GET").catch(() => ({ ok: false }));
    if (fresh.ok && fresh.data && fresh.data.status === "ready") showResult(fresh.data.text, fresh.data.segments);
  }

  // The player says where it is: highlight that line and show it as a caption under the video.
  document.addEventListener("player:time", (e) => {
    if (!segments.length || editing) return;
    const i = lineAt(segments, e.detail.part, e.detail.time);
    if (i === current) return;
    document.querySelector("#transcript-lines .ts-current")?.classList.remove("ts-current");
    current = i;
    const caption = $("player-caption");
    if (i < 0) {
      caption?.classList.add("d-none");
      return;
    }
    document.querySelector(`#transcript-lines .ts-line[data-i="${i}"]`)?.classList.add("ts-current");
    if (caption && $("captions-toggle")?.checked !== false) {
      const seg = segments[i];
      caption.textContent = `${seg.speaker ? `${seg.speaker}: ` : ""}${shown(seg.text, latin)}`;
      caption.classList.remove("d-none");
    }
  });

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
      result = await call(cfg.url, "POST", { language: $("transcript-language")?.value || "auto" });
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
    const body = segments.length ? timedText(segments, latin) : shown(plainText, latin);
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
  for (const format of ["srt", "vtt"]) {
    $(`btn-download-${format}`)?.addEventListener("click", () => {
      if (segments.length) {
        download(subtitles(segments, format, latin), `${fileStem(cfg.title, cfg.date)}-subtitles.${format}`);
      }
    });
  }
  $("btn-script")?.addEventListener("click", toggleScript);
  $("transcript-find")?.addEventListener("input", applyFilter);
  $("btn-edit-transcript")?.addEventListener("click", () => {
    setEditing(true);
    redraw();
    $("transcript-lines")?.querySelector(".ts-edit")?.focus();
  });
  $("btn-cancel-edit")?.addEventListener("click", () => {
    setEditing(false);
    redraw();
  });
  $("btn-save-edit")?.addEventListener("click", saveEdits);
  $("captions-toggle")?.addEventListener("change", (e) => {
    if (!e.currentTarget.checked) $("player-caption")?.classList.add("d-none");
  });
  if (cfg.status === "ready") {
    loadInsights(cfg);
    plainText = $("transcript-text")?.textContent || "";
    $("btn-script")?.classList.toggle("d-none", !hasBangla(plainText));
    // The page shows the plain text at once; the timed lines come with one extra request.
    call(cfg.url, "GET")
      .then(({ ok, data }) => {
        if (ok && data && data.segments) {
          segments = data.segments;
          redraw();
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
