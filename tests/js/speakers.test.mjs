// Who-spoke-when tracking while a meeting is recorded.
import assert from "node:assert/strict";
import test from "node:test";

const { SpeakerTracker, sendTurns, MAX_TURNS } = await import("../../app/static/js/speakers.js");

function tracker(names = { a: "Karim", b: "Rahim" }) {
  const clock = { t: 1000 };
  const t = new SpeakerTracker({ now: () => clock.t, nameOf: (id) => names[id] || "" });
  return { t, at: (s) => (clock.t = 1000 + s * 1000) };
}

test("speaker changes become turns in seconds from the start of the recording", () => {
  const { t, at } = tracker();
  at(1); t.update(["a"]);
  at(4); t.update(["a", "b"]); // talking over each other: both are speaking
  at(5); t.update(["b"]);
  at(8); t.update([]);
  assert.deepEqual(t.turns, [
    { name: "Karim", start: 1, end: 5 },
    { name: "Rahim", start: 4, end: 8 },
  ]);
});

test("very short blips and unknown people are not turns", () => {
  const { t, at } = tracker();
  at(1); t.update(["a"]);
  at(1.1); t.update([]);
  at(2); t.update(["ghost"]);
  at(3); t.update([]);
  assert.deepEqual(t.turns, []);
});

test("a snapshot includes turns still going; finish closes them", () => {
  const { t, at } = tracker();
  at(2); t.update(["b"]);
  at(5);
  assert.deepEqual(t.snapshot(), [{ name: "Rahim", start: 2, end: 5 }]);
  assert.deepEqual(t.turns, []); // a snapshot does not end the turn
  at(6);
  assert.deepEqual(t.finish(), [{ name: "Rahim", start: 2, end: 6 }]);
  assert.equal(t.open.size, 0);
});

test("the number of turns is capped", () => {
  const { t, at } = tracker();
  for (let i = 0; i < MAX_TURNS + 10; i++) {
    at(i); t.update(["a"]);
    at(i + 0.5); t.update([]);
  }
  assert.equal(t.turns.length, MAX_TURNS);
});

test("turns are posted with the CSRF token; failures are swallowed", async () => {
  const calls = [];
  const ok = await sendTurns("rid", [{ name: "A", start: 0, end: 1 }], "tok", async (url, opts) => {
    calls.push({ url, opts });
    return { ok: true };
  });
  assert.equal(ok, true);
  assert.equal(calls[0].url, "/api/recordings/rid/speakers");
  assert.equal(calls[0].opts.headers["X-CSRF-Token"], "tok");
  assert.deepEqual(JSON.parse(calls[0].opts.body), { turns: [{ name: "A", start: 0, end: 1 }] });
  assert.equal(await sendTurns("rid", [{ name: "A", start: 0, end: 1 }], "tok", async () => { throw new Error("x"); }), false);
  assert.equal(await sendTurns("rid", [], "tok", async () => ({ ok: true })), false); // nothing to send
});
