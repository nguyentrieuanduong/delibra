"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const { addDownloadFile } = require("../../app/static/app.js");

function button() {
  return { textContent: "Add file", disabled: false, dataset: { addFile: "/projects/P/downloads/D1/file" } };
}

test("the file is sent as the body with its name in a header", async function () {
  const calls = [], alerts = [];
  const file = { name: "Báo cáo.pdf" };
  let refreshed = 0;
  const control = button();
  await addDownloadFile(control, file, async (url, options) => {
    assert.equal(control.disabled, true);
    calls.push([url, options]);
    return { ok: true };
  }, (text) => alerts.push(text), () => { refreshed += 1; });
  assert.equal(calls[0][0], "/projects/P/downloads/D1/file");
  assert.equal(calls[0][1].body, file);
  assert.equal(calls[0][1].headers["X-File-Name"], "B%C3%A1o%20c%C3%A1o.pdf");
  assert.deepEqual([alerts, refreshed, control.disabled, control.textContent], [[], 1, false, "Add file"]);
});

test("a refusal and a lost connection pop up, and the button works again", async function () {
  const alerts = [];
  const control = button();
  const refused = { ok: false, status: 409, text: async () => '{"detail":"D1 does not need a file"}' };
  await addDownloadFile(control, { name: "a" }, async () => refused, (text) => alerts.push(text), () => {});
  await addDownloadFile(control, { name: "a" }, async () => { throw new Error("gone"); }, (text) => alerts.push(text), () => {});
  assert.deepEqual(alerts, ["D1 does not need a file", "The file could not be sent."]);
  assert.equal(control.disabled, false);
});


test("a file over the limit is refused with the limit", async function () {
  const alerts = [];
  const refused = { ok: false, status: 413, text: async () => "Request body too large" };
  await addDownloadFile(button(), { name: "a" }, async () => refused, (text) => alerts.push(text), () => {});
  assert.deepEqual(alerts, ["The file is over the 100 MB limit."]);
});
