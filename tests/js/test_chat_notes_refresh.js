const assert = require("node:assert/strict");
const test = require("node:test");
const { refreshChatNotes } = require("../../app/static/app.js");

test("the selected agent's list is re-read, and swaps out of band", () => {
  const list = { dataset: { notesUrl: "/projects/P/sessions/1/chat-notes" } };
  const source = {};
  const page = { getElementById: (id) => ({ "chat-notes-list": list, "chat-notes-refresh": source })[id] };
  const calls = [];
  assert.equal(refreshChatNotes(page, (...args) => calls.push(args)), true);
  assert.equal(calls.length, 1);
  assert.deepEqual(calls[0].slice(0, 2), ["GET", "/projects/P/sessions/1/chat-notes"]);
  assert.equal(calls[0][2].source, source);
  assert.equal(calls[0][2].swap, "none");
});

test("a page without an agent asks for nothing", () => {
  const never = () => assert.fail("no request expected");
  assert.equal(refreshChatNotes({ getElementById: () => null }, never), false);
  assert.equal(refreshChatNotes({ getElementById: () => ({ dataset: {} }) }, never), false);
});
