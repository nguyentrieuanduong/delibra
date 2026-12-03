"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const { accessEventIsNew, inLivePanel, openLivePanelForNew } = require("../../app/static/app.js");

function sectionDoc(revision) {
  return { getElementById: (id) => (id === "access-requests" ? { dataset: { revision } } : null) };
}

test("a decision refused by the server pops up like a live-list action", function () {
  const inside = { closest: (selector) => (selector === "[data-access-requests]" ? {} : null) };
  assert.equal(inLivePanel(inside), true);
});

test("only a new access revision refreshes the sections", function () {
  assert.equal(accessEventIsNew({ data: '{"revision": "10-5"}' }, sectionDoc("10-4")), true);
  assert.equal(accessEventIsNew({ data: '{"revision": "10-4"}' }, sectionDoc("10-4")), false);
  assert.equal(accessEventIsNew({ data: "not json" }, sectionDoc("10-4")), false);
  assert.equal(accessEventIsNew({ data: '{"revision": "1"}' }, { getElementById: () => null }), false);
});

test("a new waiting access item opens the collapsed Questions panel once", function () {
  const panel = { open: false };
  const section = { id: "access-requests", dataset: { pending: "1" }, closest: () => panel };
  assert.equal(openLivePanelForNew(section, '<section id="access-requests" data-pending="1">'), false);
  assert.equal(openLivePanelForNew(section, '<section id="access-requests" data-pending="2">'), true);
  assert.equal(panel.open, true);
});

const { unchangedAccessSection } = require("../../app/static/app.js");

test("a refresh that shows the same state is not swapped in (an expanded request stays open)", function () {
  const target = { dataset: { accessRequests: "", state: "abc" } };
  assert.equal(unchangedAccessSection(target, '<section data-access-requests data-state="abc">'), true);
  assert.equal(unchangedAccessSection(target, '<section data-access-requests data-state="abd">'), false);
  assert.equal(unchangedAccessSection({ dataset: { state: "abc" } }, 'data-state="abc"'), false);
  assert.equal(unchangedAccessSection(null, 'data-state="abc"'), false);
});

const { revealAccessRequest } = require("../../app/static/app.js");

test("a chat round's access line opens the Questions panel at its request", function () {
  const panel = { open: false };
  const scrolled = [];
  const request = { closest: () => panel, scrollIntoView: (options) => scrolled.push(options) };
  const doc = { getElementById: (id) => (id === "access-requests-R2" ? request : null) };
  assert.equal(revealAccessRequest(doc, "access-requests-R2"), true);
  assert.equal(panel.open, true);
  assert.deepEqual(scrolled, [{ block: "center" }]);
  assert.equal(revealAccessRequest(doc, "access-requests-R9"), false);
});

test("a refused Continue Auto pops up like the other refused forms", function () {
  const inside = { closest: (selector) => (selector === "[data-refusal-popup]" ? {} : null) };
  assert.equal(inLivePanel(inside), true);
});
