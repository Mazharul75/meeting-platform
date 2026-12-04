// Unit tests for the transcript page's meeting summary rendering (run: node --test tests/js).
import assert from "node:assert/strict";
import test from "node:test";

class FakeEl {
  constructor(tag) {
    this.tag = tag;
    this.children = [];
    this.className = "";
    this._text = "";
  }
  append(...els) {
    this.children.push(...els);
  }
  replaceChildren() {
    this.children = [];
    this._text = "";
  }
  set textContent(v) {
    this._text = v;
    this.children = [];
  }
  get textContent() {
    return this._text + this.children.map((c) => c.textContent).join("");
  }
}

const body = new FakeEl("div");
globalThis.document = {
  getElementById: (id) => (id === "insights-body" ? body : null),
  createElement: (tag) => new FakeEl(tag),
};

const {
  renderInsights, insightsAsText, fileStem, progressText, insightsStatus, clock, timedText, renderTimeline,
  subtitles, stamp, lineEnd, talkTime, lineAt, matchingLines, isUnsure,
} = await import("../../app/static/js/transcript.js");

test("renders only the sections that have items, as plain text", () => {
  renderInsights({ agenda: ["Budget review"], key_points: [], decisions: ["<b>Approved</b>"], action_items: [] });
  const headings = body.children.filter((c) => c.tag === "h3").map((h) => h.textContent);
  assert.deepEqual(headings, ["Decisions", "Agenda"]); // what hosts act on comes first
  const lists = body.children.filter((c) => c.tag === "ul");
  assert.equal(lists[0].children[0].textContent, "<b>Approved</b>"); // text, never parsed as HTML
});

test("shows a friendly message when nothing was found, and clears old content", () => {
  renderInsights({ agenda: ["old"], key_points: [], decisions: [], action_items: [] });
  renderInsights({ agenda: [], key_points: [], decisions: [], action_items: [] });
  assert.equal(body.children.length, 1);
  assert.match(body.textContent, /Nothing could be picked out/);
});

test("summary text for download lists each non-empty section", () => {
  const text = insightsAsText({ agenda: ["Budget"], key_points: [], decisions: ["Launch on 15th"], action_items: [] }, "Weekly");
  assert.equal(text, ["Weekly", "", "Decisions", "- Launch on 15th", "", "Agenda", "- Budget", ""].join("\n"));
});

test("renderInsights reports whether anything was shown", () => {
  assert.equal(renderInsights({ agenda: ["x"] }), true);
  assert.equal(renderInsights({}), false);
});

test("action items show their owner and deadline, also in the downloaded text", () => {
  const data = { action_items: [{ text: "Send the report", owner: "Sara", due: "by Friday" }, { text: "Book a room", owner: "", due: "" }] };
  renderInsights(data);
  const items = body.children.find((c) => c.tag === "ul").children;
  assert.equal(items[0].textContent, "Send the reportOwner: Sara · Due: by Friday");
  assert.equal(items[1].children.length, 0); // nothing to add when neither is known
  assert.equal(
    insightsAsText(data, "Weekly"),
    ["Weekly", "", "Action items", "- Send the report (Owner: Sara · Due: by Friday)", "- Book a room", ""].join("\n"),
  );
});

test("download file names are readable, keep Bangla, and never empty", () => {
  assert.equal(fileStem("Weekly sync: Q4 / plan", "2026-10-26"), "Weekly-sync-Q4-plan-2026-10-26");
  assert.equal(fileStem("সাপ্তাহিক টিম মিটিং", "2026-10-26"), "সাপ্তাহিক-টিম-মিটিং-2026-10-26");
  assert.equal(fileStem("", "2026-10-26"), "meeting-2026-10-26");
});

test("progress shows the part being worked on and the time so far", () => {
  const start = 0;
  assert.equal(progressText({ parts_done: 0, parts_total: 1 }, start, 10_000), "Transcribing - please keep this page open until it finishes…");
  assert.equal(
    progressText({ parts_done: 2, parts_total: 15 }, start, 4 * 60_000 + 5_000),
    "Transcribing part 3 of 15 · 4 min so far - please keep this page open until it finishes…",
  );
  assert.match(progressText({ parts_done: 15, parts_total: 15 }, start, 0), /part 15 of 15/);
});

test("summary status line counts tasks and decisions for screen readers", () => {
  assert.equal(insightsStatus({ action_items: [{}], decisions: [] }), "Summary ready: 1 action item, 0 decisions.");
});

test("times read like a video player: m:ss, and h:mm:ss after an hour", () => {
  assert.equal(clock(0), "0:00");
  assert.equal(clock(65.9), "1:05");
  assert.equal(clock(3725), "1:02:05");
});

test("downloaded transcript has a time on every line", () => {
  const text = timedText([
    { part: 1, start: 0, at: 0, text: "আজকের এজেন্ডা" },
    { part: 2, start: 10, at: 250, text: "পরের বিষয়" },
  ]);
  assert.equal(text, ["[0:00] আজকের এজেন্ডা", "[4:10] পরের বিষয়"].join("\n"));
});

test("without timed lines the plain transcript stays as it is", () => {
  assert.equal(renderTimeline([]), false);
});

const LINES = [
  { part: 1, index: 0, start: 0, at: 0, end_at: 2.5, text: "আমরা শুরু করছি", speaker: "Karim", confidence: 0.9 },
  { part: 1, index: 1, start: 3, at: 3, text: "budget approved", speaker: "Rahim", confidence: 0.3 },
  { part: 2, index: 0, start: 1, at: 241, end_at: 245, text: "ধন্যবাদ", speaker: "Karim" },
];

test("downloaded transcript names the speaker and can be in Latin letters", () => {
  assert.equal(
    timedText(LINES, true),
    ["[0:00] Karim: amra shuru korchhi", "[0:03] Rahim: budget approved", "[4:01] Karim: dhonyobad"].join("\n"),
  );
});

test("subtitle times use the SubRip and WebVTT formats", () => {
  assert.equal(stamp(3725.5), "01:02:05,500");
  assert.equal(stamp(0.0049, "."), "00:00:00.005");
  assert.equal(stamp(-3), "00:00:00,000");
});

test("a line without an end lasts until the next line, at most 6 s, or 4 s at the end", () => {
  assert.equal(lineEnd(LINES, 0), 2.5);
  assert.equal(lineEnd(LINES, 1), 9); // next line is far away: 3 + 6
  assert.equal(lineEnd([{ at: 10, text: "x" }], 0), 14);
});

test("SRT subtitles are numbered cues with speaker names", () => {
  const srt = subtitles(LINES.slice(0, 2), "srt");
  assert.equal(
    srt,
    "1\n00:00:00,000 --> 00:00:02,500\nKarim: আমরা শুরু করছি\n\n2\n00:00:03,000 --> 00:00:07,000\nRahim: budget approved\n",
  );
});

test("VTT subtitles start with the WEBVTT header", () => {
  const vtt = subtitles(LINES.slice(2), "vtt", true);
  assert.equal(vtt, "WEBVTT\n\n00:04:01.000 --> 00:04:05.000\nKarim: dhonyobad\n");
});

test("talk time adds up each speaker's lines, longest first", () => {
  assert.deepEqual(talkTime(LINES), [
    { name: "Karim", seconds: 6.5, share: 52 },
    { name: "Rahim", seconds: 6, share: 48 },
  ]);
  assert.deepEqual(talkTime([{ at: 0, text: "x" }]), []);
});

test("the playing line is found by part and time; silence after a line shows none", () => {
  assert.equal(lineAt(LINES, 1, 1.0), 0);
  assert.equal(lineAt(LINES, 1, 3.2), 1);
  assert.equal(lineAt(LINES, 2, 2), 2);
  assert.equal(lineAt(LINES, 2, 0.5), -1); // before the part's first line
  assert.equal(lineAt(LINES, 2, 30), -1); // long after the last line ended
  assert.equal(lineAt(LINES, 3, 1), -1);
});

test("search finds words in Bangla script, in Latin letters and by speaker", () => {
  assert.deepEqual(matchingLines(LINES, "শুরু"), [0]);
  assert.deepEqual(matchingLines(LINES, "shuru"), [0]);
  assert.deepEqual(matchingLines(LINES, "BUDGET"), [1]);
  assert.deepEqual(matchingLines(LINES, "karim"), [0, 2]);
  assert.deepEqual(matchingLines(LINES, "  "), [0, 1, 2]);
});

test("lines the model was unsure about are marked", () => {
  assert.deepEqual(LINES.map(isUnsure), [false, true, false]);
});
