// Bangla script -> Latin letters ("Banglish") reading aid.
import assert from "node:assert/strict";
import test from "node:test";

const { toBanglish, wordToLatin, hasBangla } = await import("../../app/static/js/banglish.js");

test("common words read the way people type them", () => {
  const cases = {
    "আমরা": "amra", "কাল": "kal", "করবো": "korbo", "করছি": "korchhi", "কথা": "kotha", "বলতে": "bolte",
    "সময়": "somoy", "মানুষ": "manush", "আজকের": "ajker", "বাংলাদেশ": "bangladesh", "তুমি": "tumi",
    "এখন": "ekhon", "ধর্ম": "dhormo", "রং": "rong", "চাঁদ": "chand", "ভালো": "bhalo", "বাড়ি": "bari",
    "শুক্রবার": "shukrobar", "আপনার": "apnar", "পাঠাবেন": "pathaben", "সবাইকে": "sobaike", "যাবো": "jabo",
  };
  for (const [bn, latin] of Object.entries(cases)) assert.equal(wordToLatin(bn), latin, bn);
});

test("the decomposed form of ড় (ড + nukta) reads the same as the single letter", () => {
  assert.equal(wordToLatin("বাড়ি"), "bari");
});

test("English words, numbers and punctuation stay; Bangla digits and the danda convert", () => {
  assert.equal(toBanglish("আমরা meeting-এ ২০২৬ সালে যাবো।"), "amra meeting-e 2026 sale jabo.");
  assert.equal(toBanglish("Budget approved, OK?"), "Budget approved, OK?");
  assert.equal(toBanglish(""), "");
  assert.equal(toBanglish(undefined), "");
});

test("hasBangla tells whether the script toggle is worth showing", () => {
  assert.equal(hasBangla("hello"), false);
  assert.equal(hasBangla("hello আমি"), true);
});
