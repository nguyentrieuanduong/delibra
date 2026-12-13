const { test } = require("node:test");
const assert = require("node:assert/strict");
const { converterBytes } = require("../../app/static/app.js");
test("shared groups count once", () => {
  const groups = [[["word"], 2], [["pptx"], 3], [["word","pptx"], 5]];
  assert.equal(converterBytes(groups, ["word","pptx"]), 10);
  assert.equal(converterBytes(groups, ["word"]), 7);
  assert.equal(converterBytes(groups, []), 0);
});
