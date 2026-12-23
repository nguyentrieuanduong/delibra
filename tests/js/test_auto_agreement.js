const assert = require("node:assert/strict");
const test = require("node:test");
const { pickMajority, syncAgreement } = require("../../app/static/app.js");

function form(policy, ticked) {
  const field = { disabled: false, max: "3", value: "1" };
  const radios = ["all_agree", "first_agree", "n_agree"].map((value) => {
    return { value, get checked() { return policy === value; }, set checked(_on) { policy = value; } };
  });
  return {
    field,
    querySelector(selector) {
      if (selector === "input[name=agreement_threshold]") return field;
      if (selector.endsWith(":checked")) return radios.find((radio) => radio.checked);
      return radios.find((radio) => selector.includes(`value=${radio.value}`));
    },
    querySelectorAll() { return ticked.map((checked) => ({ checked })); },
  };
}

test("N is editable only for N agree", () => {
  for (const [policy, disabled] of [["all_agree", true], ["first_agree", true], ["n_agree", false]]) {
    const item = form(policy, [true, true, true]);
    syncAgreement(item);
    assert.equal(item.field.disabled, disabled);
  }
});

test("Start Auto limits N to the ticked agents; Continue keeps the server's limit", () => {
  const start = form("n_agree", [true, false, true]);
  syncAgreement(start);
  assert.equal(start.field.max, "2");
  const resume = form("n_agree", []);
  syncAgreement(resume);
  assert.equal(resume.field.max, "3");
});

test("a form without the field is left alone", () => {
  assert.equal(syncAgreement({ querySelector: () => null }), false);
});

test("More than half picks N agree and the smallest majority of the ticked agents", () => {
  for (const [count, majority] of [[1, "1"], [2, "2"], [3, "2"], [4, "3"], [5, "3"], [6, "4"]]) {
    const item = form("all_agree", [...Array(count).fill(true), false]);
    assert.equal(pickMajority(item), true);
    assert.deepEqual([item.field.value, item.field.disabled], [majority, false]);
  }
});

test("Continue counts the run's agents for More than half", () => {
  const item = form("first_agree", []);
  item.field.max = "5";
  pickMajority(item);
  assert.equal(item.field.value, "3");
});
