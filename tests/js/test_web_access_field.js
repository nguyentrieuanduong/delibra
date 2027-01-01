"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const { syncEffortOptions } = require("../../app/static/app.js");

function form(choice) {
  const field = { hidden: false };
  const effort = { querySelectorAll: () => [], selectedOptions: [], querySelector: () => null };
  return {
    field,
    dataset: { agent: choice },
    querySelector(selector) {
      return { "[data-effort-select]": effort, "[data-pi-only]": field }[selector] || null;
    },
  };
}

test("web access is shown for Pi only", function () {
  for (const [choice, hidden] of [["claude", true], ["codex", true], ["pi:server-a", false]]) {
    const shown = form(choice);
    syncEffortOptions(shown);
    assert.equal(shown.field.hidden, hidden, choice);
  }
});
