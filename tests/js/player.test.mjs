// Unit tests for the recording player's part logic (run: node --test tests/js).
import assert from "node:assert/strict";
import test from "node:test";

globalThis.document = { getElementById: () => null, querySelectorAll: () => [] };
const { nextIndex, errorAction } = await import("../../app/static/js/player.js");

test("parts play one after another and stop after the last", () => {
  assert.equal(nextIndex(0, 3), 1);
  assert.equal(nextIndex(2, 3), -1);
});

test("a failing part is retried once, then skipped - never retried in a loop", () => {
  assert.equal(errorAction(0, -1, 3), "retry"); // first error: probably an expired link
  assert.equal(errorAction(0, 0, 3), "skip"); // failed again right after a retry
  assert.equal(errorAction(2, 2, 3), "stop"); // the last part: nothing to skip to
  assert.equal(errorAction(1, 0, 3), "retry"); // a different part gets its own retry
});
