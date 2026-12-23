"use strict";

const assert = require("node:assert/strict");
const test = require("node:test");
const { isFromBeforeRestore, refreshAfterRestore, restoreMarks } = require("../../app/static/app.js");

test("only an answer of the same server run and an earlier restore is old", () => {
  const cases = [["ab.0", "ab.1", true], ["ab.9", "ab.10", true], ["ab.1", "ab.1", false], ["ab.2", "ab.1", false],
    ["cd.0", "ab.1", false], [null, "ab.1", false], ["ab.0", "", false], ["x", "ab.1", false]];
  for (const [mark, newest, old] of cases) {
    assert.equal(isFromBeforeRestore(mark, newest), old, `${mark} against ${newest}`);
  }
});

test("a late event cannot lower what the page has already seen", () => {
  const marks = restoreMarks("ab.0");
  assert.equal(marks.accept("ab.2"), true);
  assert.equal(marks.accept("ab.1"), false); // the first restore's event, after the second one's answer
  assert.equal(marks.accept("ab.1"), false); // and an answer from between the two
  assert.equal(marks.accept(null), true); // another page's answer carries no mark and changes nothing
  assert.equal(marks.accept("ab.1"), false);
  assert.equal(marks.accept("cd.0"), true); // the server restarted
});

test("what the page shows is re-read once for each restore the page has not shown", () => {
  const source = { dataset: { chatUrl: "/projects/P/chat" } };
  const page = { "page-refresh": source, "chat-composer": { dataset: { sessionId: "a1" } } };
  const panels = {
    dataset: { restore: "ab.0", questionsUrl: "/projects/P/questions" },
    ownerDocument: { getElementById: (id) => page[id] || null },
  };
  const calls = [];
  const ajax = (...args) => calls.push(args);
  assert.equal(refreshAfterRestore(panels, "ab.1", ajax), true);
  assert.equal(refreshAfterRestore(panels, "ab.1", ajax), false);
  const swap = "outerHTML";
  assert.deepEqual(calls, [
    ["GET", "/projects/P/questions", { target: "#questions-panel", swap }],
    ["GET", "/projects/P/chat", { source }],
    ["GET", "/projects/P/chat/timeline", { target: "#chat-timeline", swap }],
    ["GET", "/projects/P/chat/select?refresh=1&agent=a1", { target: "#agent-sidebar", swap }],
  ]);
});
