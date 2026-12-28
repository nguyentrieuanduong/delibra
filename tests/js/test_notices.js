"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const { atPage, hasDraft, noticePath, streamFrom, takeNotice, viewHolder } = require("../../app/static/app.js");

// Web Locks as far as the page uses them: exclusive in turn, shared ones listed until released.
function browserLocks() {
  const held = [];
  let turn = Promise.resolve();
  return {
    request(name, options, callback) {
      const run = callback || options;
      if (callback) {
        const lock = { name };
        held.push(lock);
        return Promise.resolve(run()).then(() => held.splice(held.indexOf(lock), 1));
      }
      turn = turn.then(run);
      return turn;
    },
    query: async () => ({ held: held.slice() }),
  };
}

function browserStorage() {
  const items = {};
  return { getItem: (key) => items[key] || null, setItem: (key, value) => { items[key] = value; } };
}

const NOTICE = { kind: "ended", view: "chat:p1", title: "Demo", body: "Converged", url: "/projects/Demo/chat" };

function tab(locks, storage, over) {
  const did = [];
  return Object.assign({
    did, locks, storage, looking: () => false, views: () => ["chat:p1"], allowed: () => true,
    blink: () => did.push("blink"), show: () => did.push("show"),
  }, over);
}

test("of three tabs one shows a notice, and a late one stays quiet", async function () {
  const locks = browserLocks();
  const storage = browserStorage();
  const tabs = [1, 2, 3].map(() => tab(locks, storage));
  await Promise.all(tabs.map((page) => takeNotice(NOTICE, "x:1", page)));
  await takeNotice(NOTICE, "x:1", tabs[2]);
  assert.equal(tabs.flatMap((page) => page.did).join(), "show");
});

test("a page that is looked at blinks, also when its own stream is late", async function () {
  const locks = browserLocks();
  const storage = browserStorage();
  const front = tab(locks, storage, { looking: () => true });
  const back = tab(locks, storage);
  const hold = viewHolder(locks);
  hold(["chat:p1"]);
  await takeNotice(NOTICE, "x:1", back);
  assert.deepEqual(back.did, []);
  await takeNotice(NOTICE, "x:1", front);
  assert.deepEqual(front.did, ["blink"]);

  hold([]); // looked away: the next one is a notification
  await new Promise((resolve) => setTimeout(resolve));
  await takeNotice(NOTICE, "x:2", back);
  assert.deepEqual(back.did, ["show"]);
});

test("a notice that blinked is not shown by a late tab after the user looked away", async function () {
  const locks = browserLocks();
  const storage = browserStorage();
  const front = tab(locks, storage, { looking: () => true });
  await takeNotice(NOTICE, "x:1", front);
  front.looking = () => false;
  await takeNotice(NOTICE, "x:1", tab(locks, storage));
  await takeNotice(NOTICE, "x:1", front);
  assert.deepEqual(front.did, ["blink"]);

  // And the other way round: shown first, then looked at.
  const late = tab(locks, storage);
  await takeNotice(NOTICE, "x:2", late);
  late.looking = () => true;
  await takeNotice(NOTICE, "x:2", late);
  assert.deepEqual(late.did, ["show"]);
});

test("only the page a notice opens counts as already there", function () {
  assert.ok(atPage("/projects/A/chat", "/projects/A/chat", "s1"));
  assert.ok(atPage("/projects/A/chat?agent=s1", "/projects/A/chat", "s1"));
  assert.ok(!atPage("/projects/A/chat?agent=s2", "/projects/A/chat", "s1"));
  assert.ok(!atPage("/projects/A/workflows/2", "/projects/A/chat", "s1"));
});

test("typed, ticked and chosen fields are drafts", function () {
  const text = (value) => ({ value, defaultValue: "a" });
  const box = (checked) => ({ value: "on", defaultValue: "on", checked, defaultChecked: false });
  const list = (selectedIndex) => ({ selectedIndex, options: [{ defaultSelected: false }, { defaultSelected: true }] });
  assert.ok(!hasDraft([text("a"), box(false), list(1)]));
  for (const field of [text("b"), box(true), list(0)]) {
    assert.ok(hasDraft([field]));
  }
});

test("a page looking at something else does not blink, and blocked storage still shows", async function () {
  const page = tab(browserLocks(), null, { looking: () => true, views: () => ["chat:p2"] });
  await takeNotice(NOTICE, "x:1", page);
  assert.deepEqual(page.did, ["show"]);
});

test("without permission, Web Locks or names a page only blinks", async function () {
  for (const over of [{ allowed: () => false }, { locks: undefined }]) {
    const page = tab(browserLocks(), browserStorage(), over);
    await takeNotice(NOTICE, "x:1", page);
    assert.deepEqual(page.did, []);
  }
  const page = tab(undefined, null, { looking: () => true });
  await takeNotice({ kind: "ended", view: "chat:p1" }, "x:1", page);
  assert.deepEqual(page.did, ["blink"]);
});

test("a click only opens Delibra's own pages", function () {
  assert.equal(noticePath("/projects/Demo/chat?agent=1"), "/projects/Demo/chat?agent=1");
  assert.equal(noticePath("/"), "/");
  for (const url of ["//evil.example", "https://evil.example", "javascript:alert(1)", "/projects/\\evil", null]) {
    assert.equal(noticePath(url), null);
  }
});

test("a replaced page stream goes on from the last event", function () {
  assert.equal(streamFrom("/events?project=p1", "x:3"), "/events?project=p1&after=x%3A3");
  assert.equal(streamFrom("/events?project=p1&after=x%3A3", "x:4"), "/events?project=p1&after=x%3A4");
  assert.equal(streamFrom("/events", null), "/events");
  assert.equal(streamFrom("/projects/Demo/auto-runs/1/stream", "x:3"), "/projects/Demo/auto-runs/1/stream");
});
