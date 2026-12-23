"""One hidden-browser job, run by the browser pack's own Python (never imported by Delibra).

Reads the job as one JSON line. For every navigation of the main page it writes {"nav": url}
and waits for {"allow": true|false}: Delibra decides, not this process. Ends with one
{"result": …} or {"error": …} line. Standard library and Playwright only.
"""

import asyncio
import json
import os
import re
import resource
import sys

from playwright.async_api import Error, async_playwright

ARGS = [
    "--block-new-web-contents",  # the headless shell opens no second window or tab
    "--disable-quic", "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
    # Nothing resolves a name here: the proxy does.
    "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1",
]
CHALLENGE = (403, 503)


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

    def answered(self, response):
        if response.request.is_navigation_request() and response.frame == self.page.main_frame:
            # Read at once: the browser forgets a page's text when it moves on.
            self.responses.append((response, asyncio.ensure_future(self.body(response))))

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


async def main():
    job = Job(json.loads(sys.stdin.readline()))
    resource.setrlimit(resource.RLIMIT_FSIZE, (job.job["file_limit"],) * 2)  # the browser inherits it
    try:
        async with async_playwright() as pw:
            await job.open(pw)
            try:
                result = await job.fetch()
            finally:
                await job.browser.close()
    except Exception as exc:
        say(error=reason(exc))
    else:
        say(result=result)


if __name__ == "__main__":
    asyncio.run(main())
