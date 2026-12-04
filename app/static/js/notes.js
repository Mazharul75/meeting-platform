// Shared meeting notes: autosave a moment after typing stops, and never overwrite someone
// else's newer save. The server compares the version we last loaded with its own; if they
// differ it answers 409 with the newer notes and we let the person choose.

export const SAVE_DELAY_MS = 1500;
export const REFRESH_MS = 10000;

/** What to do with a save response: "saved", "conflict" or "error". Pure, for tests. */
export function saveOutcome(status) {
  if (status === 200) return "saved";
  if (status === 409) return "conflict";
  return "error";
}

/** May a background refresh replace what is on screen? Only if nobody is mid-edit. */
export function mayRefresh({ dirty, saving, conflict }) {
  return !dirty && !saving && !conflict;
}

function csrfToken() {
  return document.querySelector('meta[name="csrf-token"]')?.content || "";
}

export class NotesEditor {
  constructor(root, { fetchImpl = fetch, now = () => new Date() } = {}) {
    this.root = root;
    this.url = root.dataset.notesUrl;
    this.version = root.dataset.notesVersion || "";
    this.text = root.querySelector("textarea");
    this.status = root.querySelector(".notes-status");
    this.conflictBox = root.querySelector(".notes-conflict");
    this.fetch = (...args) => fetchImpl(...args); // never call fetch as a method: browsers throw "Illegal invocation"
    this.now = now;
    this.dirty = false;
    this.saving = false;
    this.conflict = null; // the newer server copy while a conflict is shown
    this.timer = null;
  }

  start() {
    this.text.addEventListener("input", () => {
      this.dirty = true;
      this.say("Unsaved changes…");
      clearTimeout(this.timer);
      this.timer = setTimeout(() => this.save(), SAVE_DELAY_MS);
    });
    this.root.querySelector(".notes-load-theirs")?.addEventListener("click", () => this.resolve(false));
    this.root.querySelector(".notes-keep-mine")?.addEventListener("click", () => this.resolve(true));
    window.addEventListener("beforeunload", (e) => {
      if (this.dirty) e.preventDefault();
    });
    this.refreshTimer = setInterval(() => this.refresh(), REFRESH_MS);
  }

  say(text) {
    if (this.status) this.status.textContent = text;
  }

  showConflict(server) {
    this.conflict = server;
    this.conflictBox?.classList.toggle("d-none", !server);
  }

  async save() {
    if (this.saving || this.conflict) return;
    this.saving = true;
    const sent = this.text.value;
    try {
      const res = await this.fetch(this.url, {
        method: "PUT",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json", Accept: "application/json", "X-CSRF-Token": csrfToken() },
        body: JSON.stringify({ text: sent, version: this.version }),
      });
      const data = await res.json().catch(() => ({}));
      const outcome = saveOutcome(res.status);
      if (outcome === "saved") {
        this.version = data.version;
        this.dirty = this.text.value !== sent; // typed more while saving
        this.say(this.dirty ? "Unsaved changes…" : `Saved ${this.now().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}`);
        if (this.dirty) this.timer = setTimeout(() => this.save(), SAVE_DELAY_MS);
      } else if (outcome === "conflict") {
        this.say(data.updated_by ? `${data.updated_by} saved a newer version.` : "A newer version exists.");
        this.showConflict(data);
      } else {
        this.say(res.status === 422 ? "Too long to save (20,000 characters at most)." : "Could not save - will retry.");
        if (res.status !== 422) this.timer = setTimeout(() => this.save(), SAVE_DELAY_MS * 4);
      }
    } catch (_) {
      this.say("Offline - will retry.");
      this.timer = setTimeout(() => this.save(), SAVE_DELAY_MS * 4);
    } finally {
      this.saving = false;
    }
  }

  /** keepMine: save my text over theirs (deliberately). Otherwise take theirs. */
  resolve(keepMine) {
    const server = this.conflict;
    if (!server) return;
    this.version = server.version;
    this.showConflict(null);
    if (keepMine) {
      this.save();
    } else {
      this.text.value = server.text;
      this.dirty = false;
      this.say("Loaded the latest notes.");
    }
  }

  async refresh() {
    if (!mayRefresh(this) || document.activeElement === this.text) return;
    try {
      const res = await this.fetch(this.url, { credentials: "same-origin", headers: { Accept: "application/json" } });
      if (!res.ok) return;
      const data = await res.json();
      if (data.version !== this.version && mayRefresh(this)) {
        this.text.value = data.text;
        this.version = data.version;
        if (data.updated_by) this.say(`Updated by ${data.updated_by}.`);
      }
    } catch (_) {
      /* offline: try again next time */
    }
  }
}

export function startAll(doc = document) {
  return [...doc.querySelectorAll(".notes-editor")].map((root) => {
    const editor = new NotesEditor(root);
    editor.start();
    return editor;
  });
}

if (typeof document !== "undefined" && !globalThis.__NOTES_NO_AUTOSTART) startAll();
