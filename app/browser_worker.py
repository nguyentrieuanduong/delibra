"""One hidden-browser job, run by the browser pack's own Python (never imported by Delibra).

Reads the job as one JSON line. For every navigation of the main page it writes {"nav": url}
and waits for {"allow": true|false}: Delibra decides, not this process. Ends with one
{"result": …} or {"error": …} line. Standard library and Playwright only.
"""

import asyncio
import contextlib
import json
import os
import re
import resource
import sys
import time

from playwright.async_api import Error, TimeoutError, async_playwright

ARGS = [
    "--block-new-web-contents",  # the headless shell opens no second window or tab
    "--disable-quic", "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
    # Nothing resolves a name here: the proxy does.
    "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1",
]
CHALLENGE = (403, 503)
# Answers after which the browser stays on the page it has: redirects lead on, the others have no page.
NO_PAGE = (204, 205, *range(300, 400))
FILE_MAX_BYTES = 100 * 1024 * 1024
MAX_SCREENS = 100
STEADY_CHECKS = 3  # the height must hold this many checks, CHECK_SECONDS apart, with nothing loading
CHECK_SECONDS = 0.5
STALL_CHECKS = 10
MEASURE = """() => { const e = document.scrollingElement || document.documentElement;
  return [window.scrollY, window.innerHeight, e.scrollHeight]; }"""
# A large box that scrolls by itself: what it loads while scrolling is not captured.
# The body scrolls the window itself unless <html> has its own overflow. Web components are looked into.
BOXES = """() => { const html = document.documentElement;
  const box = e => e.clientHeight >= innerHeight / 2 && e.clientWidth >= innerWidth / 2
    && e.scrollHeight > e.clientHeight * 1.2 && ["auto", "scroll"].includes(getComputedStyle(e).overflowY)
    && e !== html && e !== document.scrollingElement
    && (e !== document.body || getComputedStyle(html).overflowY !== "visible");
  const look = at => [...at.querySelectorAll("*")].some(e => box(e) || (e.shadowRoot instanceof ShadowRoot && look(e.shadowRoot)));
  return look(document); }"""
# The page with the inside of its web components, or null when it has none: page.content() leaves them out.
COMPONENTS = """() => { const roots = [];
  const look = at => { for (const e of at.querySelectorAll("*")) if (e.shadowRoot instanceof ShadowRoot) { roots.push(e.shadowRoot); look(e.shadowRoot); } };
  look(document);
  if (!roots.length) return null;
  const html = document.documentElement, inside = html.getHTML({shadowRoots: roots});
  return html.cloneNode(false).outerHTML.replace(/<[/]html>$/, "") + inside + "</html>"; }"""
MOVED = re.compile("context was destroyed|Cannot find context|navigating")  # Playwright's words
TOO_LARGE = "the finished page is over the 100 MB limit"


def reason(exc):
    """A sentence without the browser's own text, which quotes whole addresses (review DL1-6)."""
    text = str(exc)
    if not isinstance(exc, Error):
        return text if isinstance(exc, RuntimeError) else f"the browser failed ({type(exc).__name__})"
    if "crashed" in text:
        return "the page crashed; it may have used too much memory"
    if type(exc).__name__ == "TimeoutError":
        return "the page took too long"
    code = re.search(r"net::(ERR_[A-Z0-9_]+)", text)
    return f"the browser could not open the page ({code[1]})" if code else "the browser could not finish the page"


def say(**value):
    sys.stdout.write(json.dumps(value) + "\n")
    sys.stdout.flush()


class Job:
    def __init__(self, job):
        self.job = job
        self.asking = asyncio.Lock()
        self.download = asyncio.get_running_loop().create_future()
        self.responses = []
        self.refused = False
        self.loading = set()

    async def allowed(self, url):
        async with self.asking:
            say(nav=url)
            line = await asyncio.to_thread(sys.stdin.readline)
            return bool(line) and json.loads(line).get("allow") is True

    async def paused(self, event):
        request_id = event["requestId"]
        try:
            if event["frameId"] == self.main_frame and not await self.allowed(event["request"]["url"]):
                self.refused = True
                await self.cdp.send("Fetch.failRequest", {"requestId": request_id, "errorReason": "BlockedByClient"})
            else:
                await self.cdp.send("Fetch.continueRequest", {"requestId": request_id})
        except Error:
            pass  # the request ended meanwhile

    async def password(self, event):
        """The job's proxy gets its password; a site that asks for a login gets nothing."""
        answer = {"response": "CancelAuth"}
        if event["authChallenge"].get("source") == "Proxy":
            answer = {"response": "ProvideCredentials", "username": self.job["username"],
                      "password": self.job["password"]}
        try:
            await self.cdp.send("Fetch.continueWithAuth", {"requestId": event["requestId"],
                                                           "authChallengeResponse": answer})
        except Error:
            pass

    async def only_main_page(self, route):
        try:
            ours = route.request.frame.page is self.page
        except Error:
            ours = False  # a new window's first request, before its page exists
        await (route.fallback() if ours else route.abort())

    async def open(self, pw):
        self.browser = await pw.chromium.launch(
            chromium_sandbox=True, args=ARGS, downloads_path=self.job["directory"],
            proxy={"server": f"http://127.0.0.1:{self.job['port']}", "bypass": "<-loopback>",
                   "username": self.job["username"], "password": self.job["password"]},
        )
        context = await self.browser.new_context(service_workers="block", accept_downloads=True)
        self.page = await context.new_page()
        self.cdp = await context.new_cdp_session(self.page)
        self.main_frame = (await self.cdp.send("Page.getFrameTree"))["frameTree"]["frame"]["id"]
        self.cdp.on("Fetch.requestPaused", lambda event: asyncio.ensure_future(self.paused(event)))
        self.cdp.on("Fetch.authRequired", lambda event: asyncio.ensure_future(self.password(event)))
        await self.cdp.send("Fetch.enable", {
            "patterns": [{"urlPattern": "*", "resourceType": "Document"}], "handleAuthRequests": True})
        await context.route("**/*", self.only_main_page)
        context.on("page", lambda page: asyncio.ensure_future(page.close()))
        self.page.on("dialog", lambda dialog: asyncio.ensure_future(dialog.dismiss()))
        self.page.on("download", lambda item: self.download.done() or self.download.set_result(item))
        self.page.on("response", self.answered)
        self.page.on("request", lambda item: item.resource_type in ("websocket", "eventsource") or self.loading.add(item))
        for ended in ("requestfinished", "requestfailed"):
            self.page.on(ended, lambda item: self.loading.discard(item))

    def answered(self, response):
        if response.request.is_navigation_request() and response.frame == self.page.main_frame:
            # Read at once: the browser forgets a page's text when it moves on.
            self.responses.append((response, asyncio.ensure_future(self.body(response))))
            if response.status not in NO_PAGE:  # the page before it is left, and nobody says its requests ended
                self.loading &= {response.request}

    @staticmethod
    async def body(response):
        try:
            return await response.body()
        except Error:
            return None  # it became a download, or was cut off

    def finished(self):
        """The last page answer is a result: nothing more to wait for."""
        if not self.responses or not self.responses[-1][1].done():
            return False
        answer, body = self.responses[-1][0], self.responses[-1][1].result()
        if answer.status in CHALLENGE or body is None:
            return False
        return "html" not in answer.headers.get("content-type", "") or not self.job["expect_file"]

    async def fetch(self):
        opening = asyncio.ensure_future(
            self.page.goto(self.job["url"], wait_until="load", timeout=self.job["seconds"] * 1000))
        # A page whose script leads to a file at once never loads: the file ends the wait.
        await asyncio.wait((opening, self.download), return_when=asyncio.FIRST_COMPLETED)
        try:
            if opening.done():
                opening.result()
            else:
                opening.cancel()
        except Error as exc:
            if "Download is starting" not in str(exc) and not self.responses:
                raise
        # A page may check the browser by script first, then send the file.
        for _ in range(self.job["settle"] * 10):
            if self.download.done() or self.refused or self.finished():
                break
            await asyncio.sleep(0.1)
        if self.refused and self.job["expect_file"] and not self.download.done():  # the page before it is not the file; Delibra knows why
            raise RuntimeError("the page led to a refused address")
        target = os.path.join(self.job["directory"], "result")
        if self.download.done():
            item = self.download.result()
            if await item.failure():
                raise RuntimeError("the browser could not finish the download")
            os.replace(await item.path(), target)  # not a second copy
            return {"url": item.url}
        answer, body = self.responses[-1][0], await self.responses[-1][1]
        if answer.status != 200:
            raise RuntimeError(f"HTTP {answer.status} in the browser")
        if body is None:
            raise RuntimeError("the browser could not read the answer")
        with open(target, "wb") as output:
            output.write(body)
        return {"url": answer.url, "media": answer.headers.get("content-type", "")}

    async def scroll(self):
        """To the bottom, one screen at a time, until the page stops growing. Returns why it is
        incomplete, or None."""
        steady = stalled = 0
        last = None
        for _ in range(MAX_SCREENS + STALL_CHECKS * 100):
            if time.monotonic() > self.deadline:
                return "the page was still loading at the time limit"
            place = await self.ask(self.page.evaluate, MEASURE)
            top, screen, height = place
            if top + screen >= height - 2:  # at the bottom
                steady = steady + 1 if place == last and not self.loading else 0
                if steady >= STEADY_CHECKS:
                    return None
                await asyncio.sleep(CHECK_SECONDS)
            elif top >= screen * MAX_SCREENS:
                return f"the page is longer than {MAX_SCREENS} screens"
            else:
                stalled = stalled + 1 if last and top <= last[0] else 0
                if stalled >= STALL_CHECKS:
                    return "the page could not be scrolled to its end"
                await self.ask(self.page.evaluate, "y => window.scrollTo(0, y)", top + screen)
                await asyncio.sleep(0.15)
            last = place
        return "the page kept growing"

    def write(self, name, text):
        """The limit is on what is written: one character can be four bytes. A failed write leaves no file."""
        data = text.encode("utf-8", "replace")
        if len(data) > FILE_MAX_BYTES:
            raise RuntimeError(TOO_LARGE)
        path = os.path.join(self.job["directory"], name)
        try:
            with open(path, "wb") as output:
                output.write(data)
        except OSError:
            with contextlib.suppress(OSError):
                os.unlink(path)
            raise

    async def ask(self, call, *args):
        """`call(*args)`, once more when the page moved to another one meanwhile."""
        while True:
            try:
                return await call(*args)
            except Error as exc:
                if not MOVED.search(str(exc)) or time.monotonic() > self.deadline:
                    raise
                await asyncio.sleep(0.1)

    def still_a_page(self):
        """A page can move by script at any time: what the browser shows now must be a web page the
        site sent, not an error page, a refused address or something the page made."""
        if self.refused:
            raise RuntimeError("the page led to a refused address")
        status = [answer.status for answer, _ in self.responses if answer.status not in NO_PAGE][-1:]
        if status != [200]:
            raise RuntimeError(f"HTTP {status[0]} in the browser" if status else "the site sent no page")
        if not self.page.url.startswith(("http://", "https://")):  # the browser's answer, not the page's
            raise RuntimeError("the page moved to something that is not a web page")

    async def capture(self):
        """The finished page as HTML and as one MHTML file."""
        self.deadline = time.monotonic() + self.job["seconds"]
        incomplete = None
        try:
            await self.page.goto(self.job["url"], wait_until="load", timeout=self.job["seconds"] * 1000)
        except TimeoutError:
            if not self.responses:
                raise
            incomplete = "the page was still loading at the time limit"
        self.still_a_page()
        incomplete = incomplete or await self.scroll()
        boxed = await self.ask(self.page.evaluate, BOXES)
        answers = None
        while answers != len(self.responses):  # again when the page moved meanwhile: its text and address belong together
            answers = len(self.responses)
            if await self.ask(self.page.evaluate, "document.documentElement.outerHTML.length") > FILE_MAX_BYTES:
                raise RuntimeError(TOO_LARGE)
            text = await self.ask(self.page.evaluate, COMPONENTS) or await self.ask(self.page.content)
            url = self.page.url
        self.write("result", text)
        copy_problem = None
        try:
            self.write("copy", (await self.cdp.send("Page.captureSnapshot", {"format": "mhtml"}))["data"])
        except Exception as exc:
            copy_problem = "it is over the 100 MB limit" if str(exc) == TOO_LARGE else reason(exc)
        self.still_a_page()
        return {"url": url, "incomplete": incomplete, "copy_problem": copy_problem, "boxed": boxed}


async def main():
    job = Job(json.loads(sys.stdin.readline()))
    resource.setrlimit(resource.RLIMIT_FSIZE, (job.job["file_limit"],) * 2)  # the browser inherits it
    try:
        async with async_playwright() as pw:
            await job.open(pw)
            try:
                result = await (job.capture() if job.job.get("capture") else job.fetch())
            finally:
                await job.browser.close()
    except Exception as exc:
        say(error=reason(exc))
    else:
        say(result=result)


if __name__ == "__main__":
    asyncio.run(main())
