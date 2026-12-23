"""One try in the hidden browser after a refused download (DL1.3)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from app import browser_env
from app.browser_fetch import Browser, BrowserResult
from app.coding import DownloadPolicy
from app.doc_convert import ConvertResult
from app.download_fetch import FetchError
from app.download_manager import DownloadManager
from app.storage import StorageError
from tests.test_download_recovery import (
    PAGE, PDF, assert_agent_sees_only, chunks, open_turn, project_with, request, run, server_fetcher,
)


class FakeBrowser:
    def __init__(self, tmp_path: Path, answer: bytes | str) -> None:
        self.calls, self.answer, self.file = [], answer, tmp_path / "from-browser"

    async def __call__(self, browser, url, **options):
        self.calls.append((url, options["check_first"], options["expect_file"]))
        if isinstance(self.answer, str):
            raise FetchError(self.answer)
        self.file.write_bytes(self.answer)
        return await options["use"](BrowserResult(url, self.file))


@pytest.fixture
def pack(monkeypatch) -> None:
    monkeypatch.setattr(browser_env, "installed", lambda home: Browser(Path("/x"), Path("/x")))


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "used"), [(403, True), (503, True), (401, False), (404, False), (429, False)])
async def test_the_browser_tries_once_and_only_after_a_refusal(tmp_path: Path, pack, status: int, used: bool) -> None:
    store, records, settings = project_with(tmp_path, browser_retry=True)
    browser = FakeBrowser(tmp_path, "HTTP 403 in the browser")
    manager = DownloadManager(settings, {}, browse=browser,
                              fetcher=server_fetcher({"/paper.pdf": (status, {}, b"no")}))
    rid = request(records, "http://files.test/paper.pdf").id
    record = await run(manager, store, records, rid)
    assert record.state == "failed" and record.browser_retry_used is used
    record = await run(manager, store, records, rid)  # Retry: the direct download only
    assert len(browser.calls) == int(used)
    assert [attempt["by"] for attempt in record.attempts] == (["direct", "browser", "direct"] if used else ["direct"] * 2)


@pytest.mark.asyncio
async def test_no_browser_without_the_setting_or_the_pack(tmp_path: Path, monkeypatch) -> None:
    store, records, settings = project_with(tmp_path)
    browser = FakeBrowser(tmp_path, PDF)
    manager = DownloadManager(settings, {}, browse=browser, fetcher=server_fetcher({"/p.pdf": (403, {}, b"")}))
    monkeypatch.setattr(browser_env, "installed", lambda home: Browser(Path("/x"), Path("/x")))
    await run(manager, store, records, request(records, "http://files.test/p.pdf").id)
    policy = store.coding_policy()
    policy.downloads = DownloadPolicy(enabled=True, folder="raw", browser_retry=True)
    store.replace_coding_policy(policy)
    monkeypatch.setattr(browser_env, "installed", lambda home: None)
    await run(manager, store, records, request(records, "http://files.test/p.pdf").id)
    assert browser.calls == []


@pytest.mark.asyncio
async def test_a_stop_during_the_browser_try_refunds_only_that_try(tmp_path: Path, pack) -> None:
    store, records, settings = project_with(tmp_path, browser_retry=True)
    seen: list[bytes] = []

    async def browser(_browser, url, **options):
        await options["budget"].reserve(1_000)
        seen.append(records.path.read_bytes())  # Delibra stops here
        raise FetchError("stopped")

    manager = DownloadManager(settings, {}, browse=browser, fetcher=server_fetcher({"/p.pdf": (200, {}, PAGE)}))
    rid = request(records, "http://files.test/p.pdf").id
    await run(manager, store, records, rid)
    records.path.write_bytes(seen[0])
    assert records.load().run_bytes == {"1": len(PAGE) + 1_000}
    DownloadManager(settings, {}).recover(store.root)
    record, book = records.get(rid), records.load()
    assert (record.state, record.path) == ("downloaded", "raw/files.test/p.html")
    assert (book.run_bytes, book.reservations) == ({"1": len(PAGE)}, {})


@pytest.mark.asyncio
async def test_the_browsers_file_completes_the_record(tmp_path: Path, pack) -> None:
    store, records, settings = project_with(tmp_path, browser_retry=True)
    manager = DownloadManager(settings, {}, browse=FakeBrowser(tmp_path, PDF),
                              fetcher=server_fetcher({"/p.pdf": (403, {}, b"")}))
    record = await run(manager, store, records, request(records, "http://files.test/p.pdf").id)
    assert (record.state, record.path, record.warning) == ("downloaded", "raw/files.test/p.pdf", None)
    assert (store.project_path / record.path).read_bytes() == PDF


@pytest.mark.asyncio
async def test_mismatch_refused_retry_then_added_file_across_restarts(tmp_path: Path, pack) -> None:
    store, records, settings = project_with(tmp_path, browser_retry=True)
    rid = request(records, "http://files.test/paper.pdf", convert=True).id
    converted: list[str] = []
    browser = FakeBrowser(tmp_path, PAGE)

    async def convert(staged, **options) -> ConvertResult:
        converted.append(options["display_path"])
        return ConvertResult("converted", None, b"# text\n", "pdf")

    def restarted() -> DownloadManager:
        manager = DownloadManager(settings, {}, browse=browser, converter=convert,
                                  fetcher=server_fetcher({"/paper.pdf": (200, {}, PAGE)}))
        manager.recover(store.root)
        open_turn(manager, store, tmp_path / "workspace")
        return manager

    record = await run(restarted(), store, records, rid)
    assert record.path.endswith("paper.html") and record.attempts[1]["result"] == (
        "Expected a PDF, received a web page in the browser")
    records.update(rid, state="downloading")  # stopped during a second try
    manager = restarted()
    assert records.get(rid).state == "downloaded" and records.get(rid).needs_file
    claimed = manager.claim_file(store.project_path, store.root, rid, "paper (1).pdf")
    record = await manager.add_file(store.project.id, store.project_path, store.root, claimed, "paper (1).pdf", "", chunks(PDF))
    assert (record.path, record.warning, record.needs_file) == ("raw/files.test/paper_1.pdf", None, False)
    assert (store.project_path / "raw/files.test/paper.html").exists()  # the old file stays on disk
    assert [attempt["by"] for attempt in record.attempts] == ["direct", "browser", "you"]
    await manager.idle()
    record = records.get(rid)
    assert converted == ["raw/files.test/paper.html", "raw/files.test/paper_1.pdf"] and len(browser.calls) == 1
    assert record.converted_path == "raw/files.test/paper_1.pdf.md"
    assert_agent_sees_only(record, store, tmp_path / "workspace")
    restarted()
    assert_agent_sees_only(record, store, tmp_path / "workspace")
    assert len(browser.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [(200, {}, PAGE), (403, {}, b"")])
async def test_the_type_a_redirect_named_holds_for_the_browser(tmp_path: Path, pack, answer) -> None:
    store, records, settings = project_with(tmp_path, browser_retry=True)
    browser = FakeBrowser(tmp_path, PAGE)
    manager = DownloadManager(settings, {}, browse=browser, fetcher=server_fetcher({
        "/view": (302, {"Location": "/paper.pdf"}, b""), "/paper.pdf": answer}))
    record = await run(manager, store, records, request(records, "http://files.test/view").id)
    assert browser.calls == [("http://files.test/view", True, True)]
    assert record.attempts[1]["result"] == "Expected a PDF, received a web page in the browser" and record.needs_file
    kept = "raw/files.test/paper.html" if answer[0] == 200 else None
    assert record.path == kept and record.state == ("downloaded" if kept else "failed")
    again = DownloadManager(settings, {})  # after a restart the added file is judged by the same type
    claimed = again.claim_file(store.project_path, store.root, record.id, "x.png")
    if kept:
        with pytest.raises(StorageError, match="Expected a PDF"):
            await again.add_file(store.project.id, store.project_path, store.root, claimed, "x.png", "", chunks(b"\x89PNG\r\n\x1a\n"))
    else:  # nothing was saved yet: the file is kept, with its warning
        added = await again.add_file(store.project.id, store.project_path, store.root, claimed, "x.png", "", chunks(b"\x89PNG\r\n\x1a\n"))
        assert added.warning == "Expected a PDF, received a PNG image"


@pytest.mark.asyncio
async def test_a_page_in_ordinary_markup_starts_the_browser_and_keeps_no_wrong_name(tmp_path: Path, pack) -> None:
    store, records, settings = project_with(tmp_path, browser_retry=True)
    browser = FakeBrowser(tmp_path, PDF)
    manager = DownloadManager(settings, {}, browse=browser, fetcher=server_fetcher({
        "/paper.pdf": (200, {"Content-Type": "text/html"}, b"<strong>Sign in</strong>")}))
    record = await run(manager, store, records, request(records, "http://files.test/paper.pdf").id)
    assert len(browser.calls) == 1 and (record.path, record.warning) == ("raw/files.test/paper.pdf", None)
    assert record.attempts[0]["result"] == "Expected a PDF, received a web page"
    assert (store.project_path / "raw/files.test/paper.html").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [(200, {}, PAGE), (403, {}, b"")])
async def test_a_browser_file_that_cannot_be_checked_never_displaces_the_selected_one(tmp_path: Path, pack, answer) -> None:
    store, records, settings = project_with(tmp_path, browser_retry=True)
    manager = DownloadManager(settings, {}, browse=FakeBrowser(tmp_path, b"PK\x03\x04 damaged"),
                              fetcher=server_fetcher({"/a.docx": answer}))
    record = await run(manager, store, records, request(records, "http://files.test/a.docx").id)
    if answer[0] == 200:
        assert (record.path, record.warning) == ("raw/files.test/a.html", "Expected a Word file, received a web page")
        assert record.attempts[1]["result"] == "Could not check that this is a Word file; the earlier file is kept"
    else:
        assert (record.path, record.warning) == ("raw/files.test/a.docx", None)


@pytest.mark.asyncio
async def test_the_browsers_result_is_named_by_the_download_rules(tmp_path: Path, pack) -> None:
    store, records, settings = project_with(tmp_path, browser_retry=True)
    media = ["", "text/html"]

    async def browser(_browser, url, **options):
        file = tmp_path / "result"
        file.write_bytes(b"<div>Sign in</div>")
        return await options["use"](BrowserResult(finals.pop(0), file, media=media.pop(0)))

    finals = ["http://files.test/setup.dmg", "http://files.test/in"]
    manager = DownloadManager(settings, {}, browse=browser, fetcher=server_fetcher({"/view": (403, {}, b"")}))
    refused = await run(manager, store, records, request(records, "http://files.test/view").id)
    assert (refused.state, refused.reason) == ("failed", "executable file type refused (.dmg)")
    page = await run(manager, store, records, request(records, "http://files.test/view").id)
    assert (page.detected_type, page.path) == ("html", "raw/files.test/in")  # as the browser's answer declared


@pytest.mark.asyncio
async def test_no_page_opens_while_the_pack_changes(tmp_path: Path, pack, monkeypatch) -> None:
    store, records, settings = project_with(tmp_path, browser_retry=True)
    browser = FakeBrowser(tmp_path, PDF)
    manager = DownloadManager(settings, {}, browse=browser, fetcher=server_fetcher({"/p.pdf": (403, {}, b"")}))
    rid = request(records, "http://files.test/p.pdf").id
    async with manager.changing_browser():
        assert manager.browsing()
        manager._enqueue(store.project.id, store.project_path, records, rid)
        for _ in range(200):
            if records.get(rid).browser_retry_used:
                break
            await asyncio.sleep(0.02)
        assert records.get(rid).browser_retry_used and browser.calls == []
        monkeypatch.setattr(browser_env, "installed", lambda home: None)  # removed meanwhile
    await manager.idle()
    assert browser.calls == [] and records.get(rid).reason == "the browser pack is not installed"
