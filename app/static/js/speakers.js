// Who spoke when, while a meeting is recorded. LiveKit tells every participant which people are
// speaking right now (ActiveSpeakersChanged); the recording browser turns those changes into
// turns - {name, start, end} in seconds from the start of the recording - and sends them to the
// server, which puts a name in front of each transcript line. No audio analysis is needed.

export const FLUSH_MS = 60000; // sent every minute while recording, so a crash loses little
export const MAX_TURNS = 5000;
const MIN_TURN_SECONDS = 0.3; // shorter blips (a cough, a click) are not a turn

export class SpeakerTracker {
  /**
   * @param {object} o
   * @param {() => number} o.now          milliseconds, e.g. performance.now()
   * @param {(identity: string) => string} o.nameOf
   */
  constructor({ now, nameOf }) {
    this.now = now;
    this.nameOf = nameOf;
    this.startedAt = now();
    this.open = new Map(); // identity -> start (seconds)
    this.turns = [];
  }

  seconds() {
    return Math.max(0, (this.now() - this.startedAt) / 1000);
  }

  /** `identities`: everyone LiveKit says is speaking now. */
  update(identities) {
    const t = this.seconds();
    const speaking = new Set(identities);
    for (const [identity, start] of this.open) {
      if (!speaking.has(identity)) {
        this.close(identity, start, t);
        this.open.delete(identity);
      }
    }
    for (const identity of speaking) {
      if (!this.open.has(identity)) this.open.set(identity, t);
    }
  }

  close(identity, start, end) {
    if (end - start < MIN_TURN_SECONDS || this.turns.length >= MAX_TURNS) return;
    const name = (this.nameOf(identity) || "").trim();
    if (!name) return;
    this.turns.push({ name, start: round(start), end: round(end) });
  }

  /** Every finished turn, plus the ones still going (ended "now"). */
  snapshot() {
    const t = this.seconds();
    const live = [];
    for (const [identity, start] of this.open) {
      const name = (this.nameOf(identity) || "").trim();
      if (name && t - start >= MIN_TURN_SECONDS) live.push({ name, start: round(start), end: round(t) });
    }
    return [...this.turns, ...live].slice(0, MAX_TURNS);
  }

  /** Ends everything still open: call when the recording stops. */
  finish() {
    const t = this.seconds();
    for (const [identity, start] of this.open) this.close(identity, start, t);
    this.open.clear();
    return this.turns.slice();
  }
}

const round = (s) => Math.round(s * 100) / 100;

/** Sends the turns to the server. Best effort: a transcript without names is still fine. */
export async function sendTurns(recordingId, turns, csrfToken, fetchImpl = fetch) {
  if (!recordingId || !turns.length) return false;
  try {
    const res = await fetchImpl(`/api/recordings/${recordingId}/speakers`, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", Accept: "application/json", "X-CSRF-Token": csrfToken },
      body: JSON.stringify({ turns }),
    });
    return res.ok;
  } catch (_) {
    return false;
  }
}
