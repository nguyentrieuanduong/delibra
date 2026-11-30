"use strict";

// Review round 1 (U1): a network client sees every control that would start a
// code-execution turn disabled, with "Only this machine can run agents with
// code execution." The server marks them; these keep the marks in force.

const test = require("node:test");
const assert = require("node:assert/strict");
const {
  syncAutoNotesAvailability,
  syncAutoStartAvailability,
  syncComposerAvailability,
} = require("../../app/static/app.js");

function chatPage({ codeLocalOnly = false, replying = false } = {}) {
  const controls = [{ disabled: false }, { disabled: false }];
  const noteControls = [{ disabled: false }, { disabled: false }];
  const composer = {
    dataset: { sessionId: "s1", ...(codeLocalOnly ? { codeLocalOnly: "true" } : {}) },
    querySelectorAll(selector) { return selector === "[data-composer-send]" ? controls : []; },
  };
  return {
    controls, noteControls,
    querySelector(selector) {
      if (selector === "#chat-composer") return composer;
      if (selector === "#auto-status") return { dataset: { autoActive: "false", autoNotesOpen: "false" } };
      if (selector === "#agent-status-s1") {
        return { dataset: { agentStatus: replying ? "running" : "idle", agentReplying: String(replying) } };
      }
      return null;
    },
    querySelectorAll(selector) {
      if (selector === "[data-auto-notes-input]") return noteControls;
      return [];
    },
  };
}

test("the composer stays disabled for a code-execution agent on a network client", function () {
  const plain = chatPage();
  assert.equal(syncComposerAvailability(plain), false);
  assert.deepEqual(plain.controls.map((item) => item.disabled), [false, false]);
  const code = chatPage({ codeLocalOnly: true });
  assert.equal(syncComposerAvailability(code), true);
  assert.deepEqual(code.controls.map((item) => item.disabled), [true, true]);
});

test("a note to a replying code-execution agent is closed on a network client", function () {
  const plain = chatPage({ replying: true });
  assert.equal(syncAutoNotesAvailability(plain), true);
  const code = chatPage({ replying: true, codeLocalOnly: true });
  assert.equal(syncAutoNotesAvailability(code), false);
  assert.deepEqual(code.noteControls.map((item) => item.disabled), [true, true]);
});

function setupForm({ localOnly = true, checked = [true, true] } = {}) {
  const rows = [
    { checked: checked[0], code: "true" },
    { checked: checked[1], code: "false" },
  ].map((row) => ({
    dataset: { codeExecution: row.code },
    querySelector(selector) { return selector === "input[name=participant_id]" ? { checked: row.checked } : null; },
  }));
  const submit = { disabled: false };
  const hint = { hidden: true };
  return {
    submit, hint,
    dataset: localOnly ? { codeLocalOnly: "true" } : {},
    querySelectorAll(selector) { return selector === "[data-auto-order-item]" ? rows : []; },
    querySelector(selector) {
      if (selector === "button[type=submit]") return submit;
      if (selector === "[data-code-local-hint]") return hint;
      return null;
    },
  };
}

test("Auto Start is disabled on a network client while a code-execution agent is ticked", function () {
  const ticked = setupForm();
  assert.equal(syncAutoStartAvailability(ticked), true);
  assert.equal(ticked.submit.disabled, true);
  assert.equal(ticked.hint.hidden, false);

  const unticked = setupForm({ checked: [false, true] });
  assert.equal(syncAutoStartAvailability(unticked), false);
  assert.equal(unticked.submit.disabled, false);
  assert.equal(unticked.hint.hidden, true);

  const local = setupForm({ localOnly: false });
  assert.equal(syncAutoStartAvailability(local), false);
  assert.equal(local.submit.disabled, false);
});

test("Auto Start keeps the server's own disabled state (R2-Q2-1)", function () {
  const tooFew = setupForm({ localOnly: false, checked: [false, false] });
  tooFew.submit.disabled = true;
  tooFew.submit.dataset = { serverDisabled: "true" };
  assert.equal(syncAutoStartAvailability(tooFew), false);
  assert.equal(tooFew.submit.disabled, true);
});
