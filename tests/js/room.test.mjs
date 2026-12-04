// Unit tests for the meeting room controller and the device check (run: node --test tests/js).
import assert from "node:assert/strict";
import { register } from "node:module";
import test from "node:test";

register("./static_paths.mjs", import.meta.url);
globalThis.window = {}; // no LiveKit and no page: the room's start-up code stays idle
const { RoomController, startErrorMessage } = await import("../../app/static/js/room.js");
const { describeMediaError, level } = await import("../../app/static/js/lobby.js");

const enc = (obj) => new TextEncoder().encode(typeof obj === "string" ? obj : JSON.stringify(obj));

function controller({ connected = true } = {}) {
  const c = new RoomController({ isHost: false, meetingId: "m1", statusEl: { textContent: "" } });
  const sent = [];
  const local = { identity: "me", publishData: (data) => sent.push(JSON.parse(new TextDecoder().decode(data))) };
  c.room = { state: connected ? "connected" : "connecting", localParticipant: local, remoteParticipants: new Map() };
  c.updateChips = () => {}; // drawing tiles needs a page
  c.names.set("p1", "Karim");
  return { c, sent, local };
}

test("initials take the first letters of up to two words", () => {
  const { c } = controller();
  assert.equal(c.initials("hana host"), "HH");
  assert.equal(c.initials("  Md Abdul Karim "), "MA");
  assert.equal(c.initials(""), "?");
  assert.equal(c.initials(null), "?");
});

test("status text goes to the status line", () => {
  const { c } = controller();
  c.setStatus("Connected");
  assert.equal(c.statusEl.textContent, "Connected");
});

test("chat is trimmed, capped and shown as mine; empty messages are not sent", () => {
  const { c, sent } = controller();
  const shown = [];
  c.onChatMessage = (m) => shown.push(m);
  c.sendChat("   ");
  assert.equal(sent.length, 0);
  c.sendChat("  hello  ");
  c.sendChat("x".repeat(3000));
  assert.deepEqual(sent[0], { type: "chat", text: "hello" });
  assert.equal(sent[1].text.length, 2000);
  assert.deepEqual(shown[0], { name: "You", text: "hello", mine: true });
});

test("nothing is sent before the room is connected", () => {
  const { c, sent } = controller({ connected: false });
  c.sendData({ type: "reaction", key: "thumbs" });
  assert.equal(sent.length, 0);
});

test("incoming chat uses the sender's name, and text is capped", () => {
  const { c } = controller();
  const shown = [];
  c.onChatMessage = (m) => shown.push(m);
  c.handleData(enc({ type: "chat", text: "hi all" }), { identity: "p1" });
  c.handleData(enc({ type: "chat", text: "y".repeat(5000) }), { identity: "stranger" });
  assert.deepEqual(shown[0], { name: "Karim", text: "hi all", mine: false });
  assert.equal(shown[1].name, "Someone");
  assert.equal(shown[1].text.length, 2000);
});

test("broken, foreign or echoed messages are ignored", () => {
  const { c } = controller();
  const calls = [];
  c.onChatMessage = c.onReaction = c.onPollChanged = c.onLockChanged = (m) => calls.push(m);
  c.handleData(enc("{not json"), { identity: "p1" });
  c.handleData(enc({ type: "chat", text: "mine" }), undefined); // our own echo
  c.handleData(enc({ type: "chat", text: 42 }), { identity: "p1" });
  c.handleData(enc({ type: "reaction", key: "not-a-reaction" }), { identity: "p1" });
  c.handleData(enc({ type: "unknown" }), { identity: "p1" });
  assert.deepEqual(calls, []);
});

test("raised hands, reactions, polls and the lock reach their handlers", () => {
  const { c } = controller();
  const seen = [];
  c.onReaction = (r) => seen.push(["reaction", r]);
  c.onPollChanged = () => seen.push(["poll"]);
  c.onLockChanged = (locked) => seen.push(["locked", locked]);
  c.handleData(enc({ type: "hand", raised: true }), { identity: "p1" });
  assert.ok(c.raisedHands.has("p1"));
  c.handleData(enc({ type: "hand", raised: false }), { identity: "p1" });
  assert.ok(!c.raisedHands.has("p1"));
  c.handleData(enc({ type: "reaction", key: "thumbs" }), { identity: "p1" });
  c.handleData(enc({ type: "poll" }), { identity: "p1" });
  c.handleData(enc({ type: "locked", locked: 1 }), { identity: "p1" });
  assert.deepEqual(seen, [["reaction", { name: "Karim", key: "thumbs" }], ["poll"], ["locked", true]]);
});

test("raising my hand toggles and tells everyone", () => {
  const { c, sent } = controller();
  assert.equal(c.toggleHand(), true);
  assert.equal(c.toggleHand(), false);
  assert.deepEqual(sent, [{ type: "hand", raised: true }, { type: "hand", raised: false }]);
});

test("the participant list starts with me, then everyone else by name", () => {
  const { c, local } = controller();
  c.room.remoteParticipants.set("p1", { identity: "p1" });
  c.room.remoteParticipants.set("p2", { identity: "p2" });
  const list = c.participantList();
  assert.deepEqual(list.map((p) => [p.identity, p.name, p.isLocal]), [
    ["me", "You", true], ["p1", "Karim", false], ["p2", "Connecting…", false],
  ]);
  assert.equal(list[0].participant, local);
});

test("recording start errors are explained in plain words", () => {
  assert.match(startErrorMessage({ code: "storage_full" }), /storage is full/);
  assert.match(startErrorMessage({ code: "meeting_closed" }), /has ended/);
  assert.match(startErrorMessage({ code: "consent_required" }), /agrees to being recorded/);
  assert.equal(startErrorMessage({ message: "HTTP 500" }), "Could not start recording: HTTP 500");
});

test("device check explains each camera/microphone problem", () => {
  assert.match(describeMediaError({ name: "NotAllowedError" }), /Permission was denied/);
  assert.match(describeMediaError({ name: "SecurityError" }), /Permission was denied/);
  assert.match(describeMediaError({ name: "NotFoundError" }), /No camera or microphone/);
  assert.match(describeMediaError({ name: "OverconstrainedError" }), /No camera or microphone/);
  assert.match(describeMediaError({ name: "NotReadableError" }), /another app/);
  assert.equal(describeMediaError({ name: "Weird", message: "boom" }), "Could not start the camera or microphone. boom");
  assert.equal(describeMediaError(null), "Could not start the camera or microphone. ");
});

test("microphone level is the peak of the wave, doubled and capped at 1", () => {
  const analyser = (samples) => ({ getByteTimeDomainData: (buf) => buf.set(samples) });
  assert.equal(level(analyser([128, 128, 128, 128]), new Uint8Array(4)), 0); // silence
  assert.equal(level(analyser([128, 160, 96, 128]), new Uint8Array(4)), 0.5); // 32/128 * 2
  assert.equal(level(analyser([0, 255, 128, 128]), new Uint8Array(4)), 1); // loud: capped
});
