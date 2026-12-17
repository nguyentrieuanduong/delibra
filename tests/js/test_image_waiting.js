"use strict";

// U4 decision 2026-12-17 ("wait on the page"): on Linux a project image that needs converting
// is answered 503 while a document converts; the page says so and loads it again afterwards.

const test = require("node:test");
const assert = require("node:assert/strict");
const { isProjectImage, imageRetryUrl, checkWaitingImage, retryWaitingImages, IMAGE_WAITING_CLASS } =
  require("../../app/static/app.js");

function fakeImage(src) {
  const inserted = [];
  const img = {
    tagName: "IMG",
    src: "http://localhost" + src,
    dataset: {},
    getAttribute: (name) => (name === "src" ? src : null),
    setAttribute: (name, value) => { if (name === "src") { src = value; img.src = "http://localhost" + value; } },
    nextElementSibling: null,
    ownerDocument: {
      createElement: () => {
        const note = { className: "", textContent: "", attrs: {}, setAttribute(k, v) { this.attrs[k] = v; },
                       remove() { note.removed = true; } };
        return note;
      },
    },
    after: (node) => { inserted.push(node); img.nextElementSibling = node; },
  };
  img.inserted = inserted;
  return img;
}

const URL_SRC = "/projects/P/files/image?path=a.tiff&variant=preview";

test("only project image URLs are project images", function () {
  assert.equal(isProjectImage(fakeImage(URL_SRC)), true);
  assert.equal(isProjectImage(fakeImage("/static/logo.png")), false);
  assert.equal(isProjectImage({ tagName: "SCRIPT", getAttribute: () => URL_SRC }), false);
  assert.equal(isProjectImage(null), false);
});

test("a retry URL changes only its retry number", function () {
  assert.equal(imageRetryUrl(URL_SRC, 1), URL_SRC + "&retry=1");
  assert.equal(imageRetryUrl(URL_SRC + "&retry=1", 2), URL_SRC + "&retry=2");
});

test("a 503 marks the image waiting and shows the server's sentence once", async function () {
  const img = fakeImage(URL_SRC);
  const fetched = [];
  const fetchFn = async (url) => { fetched.push(url); return { status: 503, text: async () => "Waiting for a document conversion to finish." }; };
  assert.equal(await checkWaitingImage(img, fetchFn), true);
  assert.equal(img.dataset.imageWaiting, "1");
  assert.equal(img.inserted.length, 1);
  assert.equal(img.inserted[0].className, IMAGE_WAITING_CLASS);
  assert.equal(img.inserted[0].textContent, "Waiting for a document conversion to finish.");
  assert.equal(img.inserted[0].attrs.role, "status");
  await checkWaitingImage(img, fetchFn);                    // still waiting: no second note
  assert.equal(img.inserted.length, 1);
  assert.deepEqual(fetched, [img.src, img.src]);
});

test("an image ready by the time it is checked loads again at once", async function () {
  const img = fakeImage(URL_SRC);
  assert.equal(await checkWaitingImage(img, async () => ({ status: 200, text: async () => "" })), false);
  assert.equal(img.getAttribute("src"), URL_SRC + "&retry=1");
});

test("an image that loads 200 but cannot be shown reloads once, not forever", async function () {
  // Security review S2: e.g. a corrupt PNG or an SVG without xmlns is served 200.
  const img = fakeImage(URL_SRC);
  let requests = 0;
  const fetchFn = async () => { requests += 1; return { status: 200, text: async () => "" }; };
  for (let error = 0; error < 50; error += 1) {   // each reload fails again in the browser
    await checkWaitingImage(img, fetchFn);
  }
  assert.equal(img.getAttribute("src"), URL_SRC + "&retry=1");
  assert.equal(requests, 50);                       // one status check per browser error, no more
  await checkWaitingImage(img, async () => ({ status: 503, text: async () => "Waiting" }));
  assert.equal(img.dataset.imageReadyReload, undefined);   // a new wait may reload once again
});

test("an image is waiting before its sentence has arrived", async function () {
  // Review F5: a conversions event while the 503's body is still read must find it.
  const img = fakeImage(URL_SRC);
  let release;
  const body = new Promise((resolve) => { release = resolve; });
  const checking = checkWaitingImage(img, async () => ({ status: 503, text: () => body }));
  await new Promise((resolve) => setImmediate(resolve));
  const root = { querySelectorAll: () => (img.dataset.imageWaiting ? [img] : []) };
  assert.equal(retryWaitingImages(root), 1);
  release("Waiting");
  assert.equal(await checking, true);
});

test("an image that stops waiting but fails otherwise loses its note", async function () {
  const img = fakeImage(URL_SRC);
  await checkWaitingImage(img, async () => ({ status: 503, text: async () => "Waiting" }));
  await checkWaitingImage(img, async () => ({ status: 422, text: async () => "Not valid" }));
  assert.equal(img.dataset.imageWaiting, undefined);
  assert.equal(img.inserted[0].removed, true);
});

test("a Markdown image's note goes after its link, not inside it", async function () {
  const img = fakeImage(URL_SRC);
  const link = { tagName: "A", nextElementSibling: null, inserted: [] };
  link.after = (node) => { link.inserted.push(node); link.nextElementSibling = node; };
  img.parentElement = link;
  await checkWaitingImage(img, async () => ({ status: 503, text: async () => "Waiting" }));
  assert.equal(link.inserted.length, 1);
  assert.equal(img.inserted.length, 0);
  await checkWaitingImage(img, async () => ({ status: 503, text: async () => "Waiting" }));
  assert.equal(link.inserted.length, 1);
});

test("any other failure is left as it is", async function () {
  for (const status of [422, 404]) {
    const img = fakeImage(URL_SRC);
    assert.equal(await checkWaitingImage(img, async () => ({ status, text: async () => "x" })), false);
    assert.equal(img.dataset.imageWaiting, undefined);
    assert.equal(img.inserted.length, 0);
  }
  const img = fakeImage(URL_SRC);
  assert.equal(await checkWaitingImage(img, async () => { throw new Error("offline"); }), false);
});

test("waiting images load again with a new retry number", async function () {
  const img = fakeImage(URL_SRC);
  await checkWaitingImage(img, async () => ({ status: 503, text: async () => "Waiting" }));
  const other = fakeImage("/projects/P/files/image?path=b.tiff&variant=preview");
  const root = { querySelectorAll: (selector) => (selector === "img[data-image-waiting]" ? [img] : []) };
  assert.equal(retryWaitingImages(root), 1);
  assert.equal(img.getAttribute("src"), URL_SRC + "&retry=1");
  retryWaitingImages(root);
  assert.equal(img.getAttribute("src"), URL_SRC + "&retry=2");
  assert.equal(other.getAttribute("src"), "/projects/P/files/image?path=b.tiff&variant=preview");
});
