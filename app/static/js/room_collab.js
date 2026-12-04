// Meeting-room extras: guest waiting room, meeting lock, removing someone, reactions,
// connection quality, keyboard shortcuts, attendance pings, agenda and polls.
// Pure helpers are exported for tests; setupCollab() wires them to the room page.

export const REACTIONS = [
  { key: "thumbs", emoji: "👍", label: "Thumbs up" },
  { key: "clap", emoji: "👏", label: "Clap" },
  { key: "laugh", emoji: "😂", label: "Laugh" },
  { key: "heart", emoji: "❤️", label: "Love it" },
  { key: "wow", emoji: "😮", label: "Wow" },
  { key: "party", emoji: "🎉", label: "Celebrate" },
  { key: "agree", emoji: "✅", label: "Agree" },
  { key: "slower", emoji: "🐢", label: "Slow down" },
];
export const REACTION_GAP_MS = 1000;
export const REACTION_SHOW_MS = 4000;
export const ATTENDANCE_EVERY_MS = 60000;
export const WAITING_POLL_MS = 3000;
export const HOST_WAITING_POLL_MS = 4000;

export function reactionFor(key) {
  return REACTIONS.find((r) => r.key === key) || null;
}

/** Keyboard shortcut -> action name, or null. Single keys never fire while typing. */
export function shortcutFor(e) {
  const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(e.target?.tagName || "") || e.target?.isContentEditable;
  if (e.altKey && !e.ctrlKey && !e.metaKey) {
    const map = { m: "mic", v: "camera", h: "hand", s: "share", c: "chat", p: "participants", r: "reactions" };
    return map[(e.key || "").toLowerCase()] || null;
  }
  if (!typing && !e.ctrlKey && !e.metaKey && !e.altKey && e.key === "?") return "shortcuts";
  return null;
}

/** LiveKit's ConnectionQuality ("excellent" | "good" | "poor" | "lost" | "unknown") as a chip. */
export function qualityChip(quality) {
  if (quality === "poor") return { text: "Weak connection", cls: "chip-quality-poor" };
  if (quality === "lost") return { text: "Connection lost", cls: "chip-quality-lost" };
  return null; // good or unknown: say nothing, like other meeting apps
}

/** Words for the network-quality status of this device. */
export function qualityStatus(quality) {
  return { excellent: "Connection: excellent", good: "Connection: good", poor: "Connection: weak", lost: "Connection: lost" }[quality] || "";
}

/** Turn the token error into a message the person can act on. */
export function joinErrorMessage(err) {
  const code = err?.data?.error;
  if (code === "locked") return "The host has locked this meeting. Ask them to unlock it, then reload this page.";
  if (code === "denied") return "The host did not let you into this meeting.";
  if (code === "waiting") return "Still waiting for the host to let you in.";
  return "Could not join: " + (err?.message || "unknown error");
}

/** Parse the host's "one answer per line" box. */
export function parsePollOptions(text) {
  return String(text || "")
    .split(/\r?\n/)
    .map((s) => s.trim())
    .filter(Boolean);
}

export function percent(count, total) {
  return total ? Math.round((count / total) * 100) : 0;
}

// ------------------------------------------------------------------------------- DOM wiring

const $ = (id) => document.getElementById(id);

function csrfToken() {
  return document.querySelector('meta[name="csrf-token"]')?.content || "";
}

export async function api(url, { method = "POST", body, headers = {}, keepalive = false } = {}) {
  const res = await fetch(url, {
    method,
    credentials: "same-origin",
    keepalive,
    headers: { Accept: "application/json", "X-CSRF-Token": csrfToken(), ...(body !== undefined ? { "Content-Type": "application/json" } : {}), ...headers },
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  let data = null;
  try {
    data = await res.json();
  } catch (_) {
    /* no body */
  }
  if (!res.ok) {
    const err = new Error(data?.message || data?.error || data?.detail || `HTTP ${res.status}`);
    err.status = res.status;
    err.data = data;
    throw err;
  }
  return data;
}

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") node.className = v;
    else if (k === "text") node.textContent = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else if (v !== false && v !== null && v !== undefined) node.setAttribute(k, v === true ? "" : v);
  }
  node.append(...children);
  return node;
}

// ---- guest waiting room ---------------------------------------------------------------------

/** Knocks, shows the waiting screen, and resolves with the admission key once admitted. */
export async function waitForAdmission(knockUrl, { sleep = (ms) => new Promise((r) => setTimeout(r, ms)) } = {}) {
  const overlay = $("waiting-overlay");
  const text = $("waiting-text");
  const first = await api(knockUrl);
  const key = first.key;
  let status = first.status;
  while (status === "waiting") {
    overlay?.classList.remove("d-none");
    await sleep(WAITING_POLL_MS);
    try {
      status = (await api(knockUrl, { headers: { "X-Admission-Key": key } })).status;
    } catch (_) {
      if (text) text.textContent = "Connection problem - still trying…";
    }
  }
  if (status === "denied") {
    if (text) text.textContent = "The host did not let you into this meeting.";
    overlay?.classList.remove("d-none");
    const err = new Error("denied");
    err.data = { error: "denied" };
    throw err;
  }
  overlay?.classList.add("d-none");
  return key;
}

// ---- reactions ---------------------------------------------------------------------------------

export function showReaction(name, key) {
  const r = reactionFor(key);
  const stream = $("reactions-stream");
  if (!r || !stream) return;
  const bubble = el("div", { class: "room-reaction", text: `${r.emoji} ${name}: ${r.label}` });
  stream.appendChild(bubble);
  while (stream.children.length > 6) stream.firstChild.remove();
  setTimeout(() => bubble.remove(), REACTION_SHOW_MS);
}

function buildReactionMenu(controller) {
  const menu = $("reaction-menu");
  if (!menu) return;
  let last = 0;
  menu.replaceChildren(
    ...REACTIONS.map((r) =>
      el("button", {
        type: "button",
        class: "btn btn-sm btn-light",
        "data-reaction": r.key,
        text: `${r.emoji} ${r.label}`,
        onclick: () => {
          const now = Date.now();
          if (now - last < REACTION_GAP_MS) return;
          last = now;
          controller.sendData({ type: "reaction", key: r.key });
          showReaction("You", r.key);
        },
      }),
    ),
  );
}

// ---- host: waiting list and lock ----------------------------------------------------------------

function renderWaiting(cfg, list, refresh) {
  const box = $("waiting-list");
  const badge = $("waiting-badge");
  if (badge) {
    badge.classList.toggle("d-none", !list.length);
    badge.textContent = list.length ? String(list.length) : "";
  }
  if (!box) return;
  if (!list.length) {
    box.replaceChildren(el("div", { class: "small opacity-75", text: "Nobody is waiting." }));
    return;
  }
  const decide = (id, admit) => async () => {
    await api(`${cfg.apiBase}/waiting/${id}`, { body: { admit } }).catch(() => {});
    refresh();
  };
  box.replaceChildren(
    el("div", { class: "small fw-semibold mb-1", text: `Waiting to join (${list.length})` }),
    ...list.map((w) =>
      el(
        "div",
        { class: "room-waiting-row" },
        el("span", { text: w.name }),
        el(
          "span",
          { class: "d-flex gap-1" },
          el("button", { type: "button", class: "btn btn-sm btn-success", text: "Admit", onclick: decide(w.id, true) }),
          el("button", { type: "button", class: "btn btn-sm btn-outline-light", text: "Deny", onclick: decide(w.id, false) }),
        ),
      ),
    ),
  );
}

function setLockedUi(locked) {
  $("room-locked")?.classList.toggle("d-none", !locked);
  const lbl = $("btn-lock")?.querySelector(".lbl");
  if (lbl) lbl.textContent = locked ? "Unlock meeting" : "Lock meeting";
}

function hostTools(cfg, controller) {
  let seen = 0;
  const refresh = async () => {
    try {
      const data = await api(`${cfg.apiBase}/waiting`, { method: "GET" });
      renderWaiting(cfg, data.waiting, refresh);
      setLockedUi(data.locked);
      if (data.waiting.length > seen) controller.setStatus(`${data.waiting[data.waiting.length - 1].name} is waiting to join`);
      seen = data.waiting.length;
    } catch (_) {
      /* try again next time */
    }
  };
  refresh();
  setInterval(refresh, HOST_WAITING_POLL_MS);
  $("btn-lock")?.addEventListener("click", async () => {
    const locked = $("room-locked")?.classList.contains("d-none");
    try {
      const data = await api(`${cfg.apiBase}/settings`, { body: { locked } });
      setLockedUi(data.locked);
      controller.sendData({ type: "locked", locked: data.locked });
    } catch (err) {
      controller.setStatus("Could not change the lock: " + err.message);
    }
  });
}

// ---- agenda ---------------------------------------------------------------------------------------

async function loadAgenda(cfg) {
  const box = $("agenda-list");
  if (!box) return;
  try {
    const data = await api(`${cfg.apiBase}/agenda`, { method: "GET" });
    if (!data.items.length) {
      box.replaceChildren(el("p", { class: "small opacity-75", text: "No agenda for this meeting. The host can add one on the meeting page." }));
      return;
    }
    box.replaceChildren(
      ...data.items.map((item, i) => {
        const id = `agenda-item-${i}`;
        const box2 = el("input", { type: "checkbox", class: "form-check-input", id, disabled: !data.can_edit });
        box2.checked = item.done;
        box2.addEventListener("change", async () => {
          try {
            await api(`${cfg.apiBase}/agenda/${item.id}/done`, { body: { done: box2.checked } });
            loadAgenda(cfg);
          } catch (_) {
            box2.checked = !box2.checked;
          }
        });
        return el("div", { class: "room-agenda-item" + (item.done ? " agenda-done" : "") }, box2,
          el("label", { for: id, text: `${item.title} (${item.minutes} min)` }));
      }),
    );
  } catch (_) {
    box.replaceChildren(el("p", { class: "small", text: "Could not load the agenda." }));
  }
}

// ---- polls ----------------------------------------------------------------------------------------

function renderPolls(cfg, controller, polls) {
  const box = $("poll-list");
  if (!box) return;
  if (!polls.length) {
    box.replaceChildren(el("p", { class: "small opacity-75", text: "No polls yet." }));
    return;
  }
  box.replaceChildren(
    ...polls.map((p) => {
      const open = p.status === "open";
      const rows = p.options.map((opt, i) => {
        const count = p.counts ? p.counts[i] : null;
        const label = count === null ? opt : `${opt} - ${count} (${percent(count, p.total)}%)`;
        return el("button", {
          type: "button",
          class: "btn btn-sm btn-outline-light room-poll-option" + (p.my_vote === i ? " is-mine" : ""),
          disabled: !open,
          text: label + (p.my_vote === i ? " (your vote)" : ""),
          onclick: async () => {
            try {
              await api(`${cfg.apiBase}/polls/${p.id}/vote`, { body: { option: i } });
              controller.sendData({ type: "poll" });
              loadPolls(cfg, controller);
            } catch (err) {
              controller.setStatus(err.message);
            }
          },
        });
      });
      const foot = el("div", { class: "small opacity-75", text: `${open ? "Open" : "Closed"}${p.total !== null ? ` · ${p.total} vote(s)` : " · vote to see results"}` });
      const parts = [el("div", { class: "fw-semibold mb-2", text: p.question }), ...rows, foot];
      if (p.can_manage && open) {
        parts.push(el("button", {
          type: "button",
          class: "btn btn-sm btn-link text-light p-0 mt-1",
          text: "Close poll",
          onclick: async () => {
            await api(`${cfg.apiBase}/polls/${p.id}/close`).catch(() => {});
            controller.sendData({ type: "poll" });
            loadPolls(cfg, controller);
          },
        }));
      }
      return el("div", { class: "room-poll" }, ...parts);
    }),
  );
}

export async function loadPolls(cfg, controller) {
  try {
    const data = await api(`${cfg.apiBase}/polls`, { method: "GET" });
    renderPolls(cfg, controller, data.polls);
    return data.polls;
  } catch (_) {
    return [];
  }
}

function pollForm(cfg, controller) {
  const form = $("poll-form");
  form?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const error = $("poll-error");
    error?.classList.add("d-none");
    try {
      await api(`${cfg.apiBase}/polls`, {
        body: { question: $("poll-question").value, options: parsePollOptions($("poll-options").value) },
      });
      form.reset();
      controller.sendData({ type: "poll" });
      loadPolls(cfg, controller);
    } catch (err) {
      if (error) {
        error.textContent = err.message;
        error.classList.remove("d-none");
      }
    }
  });
}

// ---- attendance -------------------------------------------------------------------------------------

export function startAttendance(cfg, controller) {
  if (!cfg.attendanceUrlBase || !controller.identity) return;
  controller.leaveAttendance = attendance(cfg, controller);
}

function attendance(cfg, controller) {
  const url = () => `${cfg.attendanceUrlBase}/${controller.identity}`;
  const ping = (leaving) => api(url(), { body: { leaving }, keepalive: leaving }).catch(() => {});
  const timer = setInterval(() => ping(false), ATTENDANCE_EVERY_MS);
  window.addEventListener("pagehide", () => {
    clearInterval(timer);
    ping(true);
  });
  return ping;
}

// ---- main ----------------------------------------------------------------------------------------------

/** Called by room.js as the page starts. `ui` holds room.js's panel helpers. */
export function setupCollab(cfg, controller, ui) {
  buildReactionMenu(controller);
  controller.onReaction = ({ name, key }) => showReaction(name, key);
  controller.onPollChanged = () => {
    if ($("polls-panel")?.classList.contains("d-none")) $("poll-badge")?.classList.remove("d-none");
    else loadPolls(cfg, controller);
  };
  controller.onLockChanged = (locked) => setLockedUi(locked);
  if (cfg.isHost && cfg.apiBase) hostTools(cfg, controller);
  if (cfg.isStaff && cfg.apiBase) {
    pollForm(cfg, controller);
    $("btn-agenda")?.addEventListener("click", () => {
      ui.togglePanel("agenda-panel");
      loadAgenda(cfg);
    });
    $("btn-notes")?.addEventListener("click", () => ui.togglePanel("notes-panel"));
    $("btn-polls")?.addEventListener("click", () => {
      ui.togglePanel("polls-panel");
      $("poll-badge")?.classList.add("d-none");
      loadPolls(cfg, controller);
    });
    loadPolls(cfg, controller).then((polls) => {
      if (polls.some((p) => p.status === "open" && p.my_vote === null)) $("poll-badge")?.classList.remove("d-none");
    });
  }
}

/** Keyboard shortcuts; `actions` maps an action name to a function. */
export function bindShortcuts(actions, target = document) {
  target.addEventListener("keydown", (e) => {
    const action = shortcutFor(e);
    if (action && actions[action]) {
      e.preventDefault();
      actions[action]();
    }
  });
}
