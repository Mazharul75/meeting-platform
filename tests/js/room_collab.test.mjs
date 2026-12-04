// Unit tests for the room extras and shared notes (run: node --test tests/js).
import assert from "node:assert/strict";
import test from "node:test";

globalThis.__NOTES_NO_AUTOSTART = true;
const collab = await import("../../app/static/js/room_collab.js");
const notes = await import("../../app/static/js/notes.js");

const key = (k, extra = {}) => ({ key: k, altKey: false, ctrlKey: false, metaKey: false, target: { tagName: "BODY" }, ...extra });

test("Alt shortcuts map to room actions", () => {
  assert.equal(collab.shortcutFor(key("m", { altKey: true })), "mic");
  assert.equal(collab.shortcutFor(key("V", { altKey: true })), "camera");
  assert.equal(collab.shortcutFor(key("h", { altKey: true })), "hand");
  assert.equal(collab.shortcutFor(key("s", { altKey: true })), "share");
  assert.equal(collab.shortcutFor(key("c", { altKey: true })), "chat");
  assert.equal(collab.shortcutFor(key("p", { altKey: true })), "participants");
  assert.equal(collab.shortcutFor(key("r", { altKey: true })), "reactions");
  assert.equal(collab.shortcutFor(key("x", { altKey: true })), null);
  assert.equal(collab.shortcutFor(key("m", { altKey: true, ctrlKey: true })), null); // AltGr / browser combos
});

test("? opens the shortcut list, but never while typing", () => {
  assert.equal(collab.shortcutFor(key("?")), "shortcuts");
  assert.equal(collab.shortcutFor(key("?", { target: { tagName: "INPUT" } })), null);
  assert.equal(collab.shortcutFor(key("?", { target: { tagName: "TEXTAREA" } })), null);
  assert.equal(collab.shortcutFor(key("?", { target: { tagName: "DIV", isContentEditable: true } })), null);
  assert.equal(collab.shortcutFor(key("m")), null); // plain letters do nothing
});

test("only known reactions are accepted", () => {
  assert.equal(collab.reactionFor("clap").label, "Clap");
  assert.equal(collab.reactionFor("<img src=x>"), null);
  assert.equal(new Set(collab.REACTIONS.map((r) => r.key)).size, collab.REACTIONS.length);
  for (const r of collab.REACTIONS) assert.ok(r.label.length > 1, "every reaction has a text label");
});

test("connection quality chips only for weak or lost connections", () => {
  assert.equal(collab.qualityChip("excellent"), null);
  assert.equal(collab.qualityChip("good"), null);
  assert.equal(collab.qualityChip(undefined), null);
  assert.deepEqual(collab.qualityChip("poor"), { text: "Weak connection", cls: "chip-quality-poor" });
  assert.equal(collab.qualityChip("lost").cls, "chip-quality-lost");
  assert.equal(collab.qualityStatus("poor"), "Connection: weak");
  assert.equal(collab.qualityStatus("unknown"), "");
});

test("join errors become messages people can act on", () => {
  assert.match(collab.joinErrorMessage({ data: { error: "locked" } }), /locked this meeting/);
  assert.match(collab.joinErrorMessage({ data: { error: "denied" } }), /did not let you in/);
  assert.match(collab.joinErrorMessage(new Error("HTTP 500")), /Could not join: HTTP 500/);
});

test("poll answers are one per line, blanks dropped", () => {
  assert.deepEqual(collab.parsePollOptions(" Rice \r\n\nNoodles\n  "), ["Rice", "Noodles"]);
  assert.deepEqual(collab.parsePollOptions(""), []);
  assert.equal(collab.percent(1, 3), 33);
  assert.equal(collab.percent(0, 0), 0);
});

test("waitForAdmission knocks, waits, and returns the key once admitted", async () => {
  const calls = [];
  const answers = [{ key: "secret", status: "waiting" }, { status: "waiting" }, { status: "admitted" }];
  const overlay = { hidden: true, classList: { remove: () => (overlay.hidden = false), add: () => (overlay.hidden = true) } };
  globalThis.document = {
    getElementById: (id) => (id === "waiting-overlay" ? overlay : null),
    querySelector: () => ({ content: "csrf" }),
  };
  globalThis.fetch = async (url, opts) => {
    calls.push(opts.headers["X-Admission-Key"] || null);
    return { ok: true, status: 200, json: async () => answers.shift() };
  };
  const got = await collab.waitForAdmission("/join/t/knock?name=A", { sleep: async () => {} });
  assert.equal(got, "secret");
  assert.deepEqual(calls, [null, "secret", "secret"]);
  assert.equal(overlay.hidden, true);
});

test("waitForAdmission stops with an error when the host says no", async () => {
  const answers = [{ key: "k", status: "waiting" }, { status: "denied" }];
  globalThis.fetch = async () => ({ ok: true, status: 200, json: async () => answers.shift() });
  await assert.rejects(collab.waitForAdmission("/k", { sleep: async () => {} }), (err) => err.data.error === "denied");
});

test("api() keeps the server's error code for the caller", async () => {
  globalThis.fetch = async () => ({ ok: false, status: 423, json: async () => ({ error: "locked", message: "The host has locked this meeting." }) });
  await assert.rejects(collab.api("/x"), (err) => err.status === 423 && err.data.error === "locked");
});

// ------------------------------------------------------------------------------------- notes

test("notes save outcome and refresh rules", () => {
  assert.equal(notes.saveOutcome(200), "saved");
  assert.equal(notes.saveOutcome(409), "conflict");
  assert.equal(notes.saveOutcome(500), "error");
  assert.equal(notes.mayRefresh({ dirty: false, saving: false, conflict: null }), true);
  assert.equal(notes.mayRefresh({ dirty: true, saving: false, conflict: null }), false);
  assert.equal(notes.mayRefresh({ dirty: false, saving: false, conflict: { text: "x" } }), false);
});

function fakeEditorRoot(value = "") {
  const classes = new Set(["d-none"]);
  const status = { textContent: "" };
  const conflict = { classList: { toggle: (c, on) => (on ? classes.add(c) : classes.delete(c)) } };
  const text = { value, addEventListener() {} };
  const root = {
    dataset: { notesUrl: "/api/meetings/1/notes", notesVersion: "v1" },
    querySelector: (sel) => ({ textarea: text, ".notes-status": status, ".notes-conflict": conflict }[sel] || null),
  };
  return { root, text, status, conflictHidden: () => classes.has("d-none") };
}

test("a saved note keeps the new version for the next save", async () => {
  globalThis.document = { querySelector: () => ({ content: "csrf" }) };
  const sent = [];
  const f = fakeEditorRoot("hello");
  const ed = new notes.NotesEditor(f.root, {
    fetchImpl: async (url, opts) => {
      sent.push(JSON.parse(opts.body));
      return { status: 200, json: async () => ({ text: "hello", version: "v2", updated_by: "Hana" }) };
    },
    now: () => new Date(2026, 0, 1, 9, 5),
  });
  await ed.save();
  assert.deepEqual(sent, [{ text: "hello", version: "v1" }]);
  assert.equal(ed.version, "v2");
  assert.equal(ed.dirty, false);
  assert.match(f.status.textContent, /^Saved /);
});

test("a conflict shows both choices and never overwrites silently", async () => {
  globalThis.document = { querySelector: () => ({ content: "csrf" }) };
  let calls = 0;
  const f = fakeEditorRoot("mine");
  const ed = new notes.NotesEditor(f.root, {
    fetchImpl: async () => {
      calls++;
      return calls === 1
        ? { status: 409, json: async () => ({ error: "conflict", text: "theirs", version: "v9", updated_by: "Ivy" }) }
        : { status: 200, json: async () => ({ text: "mine", version: "v10" }) };
    },
  });
  await ed.save();
  assert.equal(f.conflictHidden(), false);
  assert.match(f.status.textContent, /Ivy saved a newer version/);
  await ed.save(); // blocked while the conflict is open
  assert.equal(calls, 1);

  ed.resolve(false); // load theirs
  assert.equal(f.text.value, "theirs");
  assert.equal(ed.version, "v9");
  assert.equal(f.conflictHidden(), true);
});

test("keep mine saves over the newer version on purpose", async () => {
  globalThis.document = { querySelector: () => ({ content: "csrf" }) };
  const bodies = [];
  const f = fakeEditorRoot("mine");
  const ed = new notes.NotesEditor(f.root, {
    fetchImpl: async (url, opts) => {
      bodies.push(JSON.parse(opts.body));
      return bodies.length === 1
        ? { status: 409, json: async () => ({ text: "theirs", version: "v9" }) }
        : { status: 200, json: async () => ({ text: "mine", version: "v10" }) };
    },
  });
  await ed.save();
  ed.resolve(true);
  await new Promise((r) => setTimeout(r, 0));
  assert.deepEqual(bodies[1], { text: "mine", version: "v9" });
  assert.equal(ed.version, "v10");
});
