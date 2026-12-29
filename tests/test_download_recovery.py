"""A refused or wrong download is explained, and the user can add the file (DL1.2, DL1.3)."""

from __future__ import annotations

import asyncio
from hashlib import sha256
import json
from pathlib import Path
from urllib.parse import quote

from fastapi.testclient import TestClient
import pytest

from app import security
from app.coding import DownloadPolicy
from app.download_fetch import Fetcher
from app.download_manager import DownloadManager, DownloadTurn
from app.doc_convert import ConvertResult
from app.download_store import DownloadStore, render_index, render_status
from app.config import Settings
from app.storage import ProjectStore, RegistryStore, StorageError
from tests.test_download_fetch import Server
from tests.test_routes_downloads import LOCAL, add, base, downloads_app

PDF = b"%PDF-1.7 body"
PAGE = b"<!doctype html><html>log in</html>"


def project_with(tmp_path: Path, **downloads):
    home, folder = tmp_path / "home", tmp_path / "project"
    folder.mkdir()
    store = ProjectStore(RegistryStore(home).register("Research", folder))
    policy = store.coding_policy()
    policy.downloads = DownloadPolicy(enabled=True, folder="raw", **downloads)
    store.replace_coding_policy(policy)
    return store, DownloadStore(store.root), Settings(home=home)


def server_fetcher(routes) -> Fetcher:
    server = Server(routes)
    return Fetcher(resolve=server.resolve({"files.test": "127.0.0.1"}), address_allowed=lambda a: True)


def request(records: DownloadStore, url: str, filename: str | None = None, *, convert: bool = False):
    return records.add(url, purpose="", filename=filename, flags=[], auto_run=1, cycle=1, round_n=1, agent="a" * 32,
                       agent_name="Alpha", folder="raw", convert=convert)


async def run(manager: DownloadManager, store: ProjectStore, records: DownloadStore, rid: str):
    manager._enqueue(store.project.id, store.project_path, records, rid)
    await manager.idle()
    return records.get(rid)


@pytest.mark.asyncio
@pytest.mark.parametrize("page", [PAGE, b"<title>File error</title><p>No file</p><pre>\n%PDF-1.7\n</pre>"])
async def test_a_web_page_for_a_pdf_link_is_named_and_reported_as_one(tmp_path: Path, page: bytes) -> None:
    store, records, settings = project_with(tmp_path)
    manager = DownloadManager(settings, {}, fetcher=server_fetcher({"/paper.pdf": (200, {}, page)}))
    record = await run(manager, store, records, request(records, "http://files.test/paper.pdf").id)
    assert (record.state, record.path) == ("downloaded", "raw/files.test/paper.html")
    assert record.warning == "Expected a PDF, received a web page"
    assert b'"warning": "Expected a PDF, received a web page"' in render_status([record])
    assert b"html (Expected a PDF, received a web page)" in render_index([record])


def open_turn(manager: DownloadManager, store: ProjectStore, workspace: Path) -> None:
    """The requesting agent's turn, whose status file is what it reads."""

    (workspace / "downloads").mkdir(parents=True, exist_ok=True)
    manager.begin_turn(DownloadTurn(
        project_id=store.project.id, project_root=store.project_path, store_root=store.root, session_id="a" * 32,
        agent="fake", agent_name="Alpha", temp_dir=workspace, auto_run=1, cycle=1, round_n=1,
        policy=store.coding_policy().downloads, channel="mcp"))


def assert_agent_sees_only(record, store: ProjectStore, workspace: Path) -> None:
    """Both files on disk name the added file and its own text, whose bytes are there."""

    status = (workspace / "downloads/status.json").read_text()
    index = (store.project_path / "raw/index.md").read_text()
    [row] = json.loads(status)["requests"]
    assert (row["path"], row["converted"]) == (record.path, record.converted_path)
    assert row["sha256"] == sha256(PDF).hexdigest() == sha256((store.project_path / row["path"]).read_bytes()).hexdigest()
    assert (store.project_path / row["converted"]).read_bytes() == b"# text\n"
    assert record.path in index and "paper.html" not in status + index


async def chunks(*parts: bytes):
    for part in parts:
        yield part


@pytest.mark.asyncio
async def test_mismatch_then_added_file_across_restarts(tmp_path: Path) -> None:
    store, records, settings = project_with(tmp_path)
    rid = request(records, "http://files.test/paper.pdf", convert=True).id
    converted: list[str] = []

    async def convert(staged, **options) -> ConvertResult:
        converted.append(options["display_path"])
        return ConvertResult("converted", None, b"# text\n", "pdf")

    def restarted() -> DownloadManager:
        manager = DownloadManager(settings, {}, converter=convert,
                                  fetcher=server_fetcher({"/paper.pdf": (200, {}, PAGE)}))
        manager.recover(store.root)
        open_turn(manager, store, tmp_path / "workspace")
        return manager

    record = await run(restarted(), store, records, rid)
    assert record.path.endswith("paper.html") and record.attempts[0]["result"] == (
        "Expected a PDF, received a web page")
    records.update(rid, state="downloading")  # stopped after the file was saved
    manager = restarted()
    assert records.get(rid).state == "downloaded" and records.get(rid).needs_file
    claimed = manager.claim_file(store.project_path, store.root, rid, "paper (1).pdf")
    record = await manager.add_file(store.project.id, store.project_path, store.root, claimed, "paper (1).pdf", "", chunks(PDF))
    assert (record.path, record.warning, record.needs_file) == ("raw/files.test/paper_1.pdf", None, False)
    assert (store.project_path / "raw/files.test/paper.html").exists()  # the old file stays on disk
    assert [attempt["by"] for attempt in record.attempts] == ["direct", "you"]
    await manager.idle()
    record = records.get(rid)
    assert converted == ["raw/files.test/paper.html", "raw/files.test/paper_1.pdf"]
    assert record.converted_path == "raw/files.test/paper_1.pdf.md"
    assert_agent_sees_only(record, store, tmp_path / "workspace")
    (tmp_path / "workspace/downloads/status.json").unlink()
    restarted()  # one more restart writes the same again
    assert_agent_sees_only(record, store, tmp_path / "workspace")


@pytest.mark.asyncio
@pytest.mark.parametrize("lost", ["write", "answer"])
async def test_an_added_file_whose_record_fails_is_removed_unless_it_was_saved(tmp_path: Path, monkeypatch, lost) -> None:
    store, records, settings = project_with(tmp_path)
    rid = request(records, "http://files.test/p.pdf").id
    records.update(rid, state="failed")
    manager, really_update = DownloadManager(settings, {}), DownloadStore.update

    def update(self, changed, **changes):
        if changes.get("state") != "downloaded":
            return really_update(self, changed, **changes)
        if lost == "answer":  # the new file is in place, then syncing its folder fails
            really_update(self, changed, **changes)
        raise StorageError("write failed")

    async def adding():
        claimed = manager.claim_file(store.project_path, store.root, rid, "p.pdf")
        try:
            return await manager.add_file(store.project.id, store.project_path, store.root, claimed, "p.pdf", "", chunks(PDF))
        finally:
            manager.drop_claim(store.root, rid)

    folder = store.project_path / "raw/files.test"
    with monkeypatch.context() as patch:
        patch.setattr(DownloadStore, "update", update)
        if lost == "answer":
            assert (await adding()).path == "raw/files.test/p.pdf"
        else:
            with pytest.raises(StorageError, match="write failed"):
                await adding()
            assert (records.get(rid).state, records.load().run_bytes, list(folder.iterdir())) == ("failed", {"1": 0}, [])
    if lost == "write":
        assert (await adding()).path == "raw/files.test/p.pdf"
    assert [path.name for path in folder.iterdir()] == ["p.pdf"]
    assert (records.load().run_bytes, records.load().reservations) == ({"1": len(PDF)}, {})


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["direct", "added"])
async def test_a_stop_right_after_the_file_was_selected_keeps_its_charge(tmp_path: Path, monkeypatch, how: str) -> None:
    """The state at the interruption itself, before the reservation is closed (DL1-11)."""

    store, records, settings = project_with(tmp_path)
    rid = request(records, "http://files.test/p.pdf").id
    really_update, stopped = DownloadStore.update, []

    def update(self, changed, **changes):
        record = really_update(self, changed, **changes)
        if changes.get("path"):
            stopped.append(self.path.read_bytes())
        return record

    monkeypatch.setattr(DownloadStore, "update", update)
    manager = DownloadManager(settings, {}, fetcher=server_fetcher({"/p.pdf": (200, {}, PDF)}))
    if how == "direct":
        await run(manager, store, records, rid)
    else:
        records.update(rid, state="failed")
        claimed = manager.claim_file(store.project_path, store.root, rid, "p.pdf")
        await manager.add_file(store.project.id, store.project_path, store.root, claimed, "p.pdf", "", chunks(PDF))
    at_the_stop = stopped[0]  # a download names its file again when it is settled
    records.path.write_bytes(at_the_stop)
    records.reserve("1", 500, rid)  # what a next try held when Delibra stopped
    DownloadManager(settings, {}).recover(store.root)
    record, book = records.get(rid), records.load()
    assert (record.state, record.size, book.run_bytes, book.reservations) == ("downloaded", len(PDF), {"1": len(PDF)}, {})


@pytest.mark.asyncio
async def test_a_conversion_and_an_added_file_never_overlap(tmp_path: Path) -> None:
    store, records, settings = project_with(tmp_path)
    started, release = asyncio.Event(), asyncio.Event()

    async def convert(staged, **options) -> ConvertResult:
        started.set()
        await release.wait()
        return ConvertResult("converted", None, b"# old page\n", "html")

    manager = DownloadManager(settings, {}, converter=convert, fetcher=server_fetcher({"/p.pdf": (200, {}, PAGE)}))
    rid = request(records, "http://files.test/p.pdf").id
    await run(manager, store, records, rid)
    records.update(rid, convert=True, convert_state="failed")
    where = (store.project_path, store.root, rid)
    claimed = manager.claim_file(*where, "p.pdf")  # the file first: the conversion waits for another click
    with pytest.raises(StorageError, match="being added"):
        manager.retry_conversion(*where, store.project.id)
    assert records.get(rid).convert_state == "failed"
    manager.drop_claim(store.root, rid)
    manager.retry_conversion(*where, store.project.id)  # the conversion first: the file waits
    await asyncio.wait_for(started.wait(), 4)
    with pytest.raises(StorageError, match="being converted"):
        manager.claim_file(*where, "p.pdf")
    # Should a new file be selected all the same, the old file's text is not given to it.
    records.update(rid, path="raw/files.test/other.pdf", sha256="0" * 64, convert_state=None)
    release.set()
    await manager.idle()
    assert (records.get(rid).converted_path, records.get(rid).convert_state) == (None, None)
    assert not list(store.project_path.rglob("*.html.md"))
    started.clear()
    records.update(rid, path=claimed.path, sha256=claimed.sha256, convert_state="failed")
    claimed = manager.claim_file(*where, "p.pdf")
    record = await manager.add_file(store.project.id, *where[:2], claimed, "p.pdf", "", chunks(PDF))
    await manager.idle()
    assert records.get(rid).converted_path == f"{record.path}.md" and record.path.endswith(".pdf")


def failed(tmp_path: Path, **changes):
    app, project, records = downloads_app(tmp_path)
    record = add(records, "https://a.org/paper.pdf", state="failed")
    records.update(record.id, **changes)
    return app, project, records, f"{base(project)}/downloads/{record.id}/file"


def parts(project) -> list[str]:
    folder = Path(project.path) / "raw"
    return [path.name for path in folder.rglob("*") if path.is_file() and path.name != "index.md"]


def test_add_file_completes_a_failed_request(tmp_path: Path) -> None:
    app, project, records, url = failed(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        done = client.post(url, content=PDF, headers={"X-File-Name": quote("Báo cáo.pdf")})
        again = client.post(url, content=PDF, headers={"X-File-Name": "x.pdf"})
        panel = client.get(f"{base(project)}/downloads").text
    record = records.get("D1")
    assert (done.status_code, record.state, record.path) == (204, "downloaded", "raw/a.org/Bao_cao.pdf")
    assert record.attempts[-1]["by"] == "you" and "your file (added by you)" in panel
    assert again.status_code == 409 and records.load().reservations == {}
    assert records.load().run_bytes == {"1": len(PDF)}


@pytest.mark.parametrize(("name", "body", "status", "reason"), [
    ("setup.exe", PDF, 409, "Executable file type refused (.exe)"),
    ("paper.pdf", b"\x7fELF" + b"x" * 64, 409, "executable content refused"),
])
def test_add_file_refuses_programs_and_leaves_nothing(tmp_path: Path, name, body, status, reason) -> None:
    app, project, records, url = failed(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        refused = client.post(url, content=body, headers={"X-File-Name": name})
    assert refused.status_code == status and reason in refused.json()["detail"]
    assert parts(project) == [] and records.load().run_bytes.get("1", 0) == 0 and records.get("D1").state == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["cut off", "cancelled", "refused"])
async def test_an_upload_that_saves_nothing_costs_nothing(tmp_path: Path, monkeypatch, end: str) -> None:
    monkeypatch.setattr("app.download_store.RUN_MAX_BYTES", len(PDF) + 1)  # room for one file only
    store, records, settings = project_with(tmp_path)
    rid = request(records, "http://files.test/p.pdf").id
    records.update(rid, state="failed")
    manager = DownloadManager(settings, {})

    async def body():
        yield PDF[:9]
        if end == "cut off":
            raise ConnectionError
        if end == "refused":
            records.update(rid, state="awaiting")
            return
        await asyncio.sleep(60)

    def adding(chunks):
        claimed = manager.claim_file(store.project_path, store.root, rid, "p.pdf")
        return asyncio.create_task(
            manager.add_file(store.project.id, store.project_path, store.root, claimed, "p.pdf", "", chunks))

    task = adding(body())
    await asyncio.sleep(0.05)
    if end == "cancelled":
        task.cancel()
    with pytest.raises((ConnectionError, asyncio.CancelledError, StorageError)):
        await task
    book = records.load()
    assert (book.run_bytes, book.reservations) == ({"1": 0}, {})
    manager.drop_claim(store.root, rid)
    records.update(rid, state="failed")
    assert (await adding(chunks(PDF))).state == "downloaded"
    assert records.load().run_bytes == {"1": len(PDF)}


@pytest.mark.parametrize("declared", [True, False])
def test_an_oversized_body_is_refused_with_or_without_a_length(tmp_path: Path, monkeypatch, declared: bool) -> None:
    monkeypatch.setattr(security, "ADD_FILE_MAX_BYTES", 3 * 1024 * 1024)
    app, project, records, url = failed(tmp_path)
    big = PDF + b"x" * (3 * 1024 * 1024)
    pieces = (big[start:start + 65_536] for start in range(0, len(big), 65_536))
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        within = client.post(url.replace("/D1/", "/D9/"), content=PDF)
        refused = client.post(url, content=big if declared else pieces, headers={"X-File-Name": "p.pdf"})
        other = client.post(url.removesuffix("/file") + "/retry", content=b"x" * (2 * 1024 * 1024 + 1))
    assert within.status_code == 404 and refused.status_code == 413 and other.status_code == 413
    assert parts(project) == [] and records.load().run_bytes.get("1", 0) == 0


def test_add_file_is_for_this_machine_and_this_state(tmp_path: Path) -> None:
    app, project, records, url = failed(tmp_path)
    with TestClient(app, base_url="http://localhost", client=("192.168.1.9", 5000)) as client:
        assert client.post(url, content=PDF).status_code == 403
    records.update("D1", state="awaiting")
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        assert client.post(url, content=PDF).status_code == 409
    assert parts(project) == []


@pytest.mark.asyncio
async def test_two_files_at_once_and_a_retry_meanwhile_are_refused(tmp_path: Path) -> None:
    store, records, settings = project_with(tmp_path)
    rid = request(records, "http://files.test/p.pdf").id
    records.update(rid, state="failed")
    manager, gate = DownloadManager(settings, {}), asyncio.Event()

    async def slow():
        yield PDF
        await gate.wait()

    claimed = manager.claim_file(store.project_path, store.root, rid, "p.pdf")
    first = asyncio.create_task(
        manager.add_file(store.project.id, store.project_path, store.root, claimed, "p.pdf", "", slow()))
    await asyncio.sleep(0.05)
    for refused in (lambda: manager.claim_file(store.project_path, store.root, rid, "p.pdf"),
                    lambda: manager.retry(store.project_path, store.root, rid)):
        with pytest.raises(Exception, match="being added"):
            refused()
    gate.set()
    assert (await first).state == "downloaded"
    assert len([p for p in (store.project_path / "raw").rglob("*.pdf")]) == 1


def test_flagged_requests_are_counted_explained_and_can_be_settled(tmp_path: Path) -> None:
    app, project, records = downloads_app(tmp_path)
    add(records, "https://a.org/x?k=1", flags=["encoded-blob"])
    add(records, "https://a.org/new", state="failed")
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        panel = client.get(f"{base(project)}/downloads").text
        chat = client.get(f"{base(project)}/chat").text
        settled = client.post(f"{base(project)}/downloads/D1/refuse").text
    assert "Downloads (1 flagged)" in panel and "Downloads (1 flagged)" in chat and "Many paper and file links look like this too." in panel
    assert panel.index('id="download-D1"') < panel.index('id="download-D2"')
    assert "flagged" not in settled


@pytest.mark.parametrize(("url", "masked", "link"), [
    ("https://a.org/x.pdf", False, True), ("https://a.org/x.pdf", True, False), ("javascript:alert(1)", False, False),
])
def test_the_browser_link_is_only_a_plain_visible_address(tmp_path: Path, url, masked, link) -> None:
    app, project, records = downloads_app(tmp_path)
    add(records, url, state="failed")
    records.update("D1", masked=masked)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        panel = client.get(f"{base(project)}/downloads").text
    assert ("Open in browser" in panel) is link and 'href="javascript' not in panel
    if link:
        assert 'rel="noopener noreferrer" referrerpolicy="no-referrer"' in panel


SIGN_IN = b"<div>Sign in</div><script>document.title = 'Login'</script>"
DECLARED = {"Content-Type": "text/html; charset=utf-8"}


@pytest.mark.asyncio
async def test_a_declared_page_without_a_known_opening_is_named_as_one(tmp_path: Path) -> None:
    store, records, settings = project_with(tmp_path)
    manager = DownloadManager(settings, {}, fetcher=server_fetcher({
        "/paper.pdf": (200, DECLARED, SIGN_IN), "/news": (200, DECLARED, SIGN_IN), "/start": (302, {"Location": "/paper.pdf"}, b""),
        "/long.gz": (200, DECLARED, SIGN_IN)}))
    record = await run(manager, store, records, request(records, "http://files.test/paper.pdf").id)
    assert (record.path, record.warning) == ("raw/files.test/paper.html", "Expected a PDF, received a web page")
    assert "Expected a PDF, received a web page" in render_status([record]).decode()
    page = await run(manager, store, records, request(records, "http://files.test/news").id)
    assert (page.detected_type, page.warning) == ("html", None)
    long = await run(manager, store, records, request(records, "http://files.test/long.gz", "a" * 60 + ".gz").id)
    leaf = long.path.rpartition("/")[2]
    assert leaf.endswith(".html") and len(leaf) + len("-1000") + len(".md") <= 64  # its own rename keeps the limit


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["too large", "stopped", "timeout", "crash"])
async def test_a_redirects_type_is_kept_however_the_download_ends(tmp_path: Path, monkeypatch, answer: str) -> None:
    """Known from the moment the redirect came, so a file added later is judged by it (DL1-15)."""

    from app import download_fetch

    store, records, settings = project_with(tmp_path)
    fetcher = server_fetcher({"/view": (302, {"Location": "/paper.pdf"}, b""), "/paper.pdf": (200, {}, b"a" * 129)})
    manager, reached = DownloadManager(settings, {}, fetcher=fetcher), asyncio.Event()
    rid = request(records, "http://files.test/view").id
    with monkeypatch.context() as patch:
        if answer == "too large":
            patch.setattr(download_fetch, "FILE_MAX_BYTES", 128)
        elif answer == "crash":
            def broken(*args):
                raise OSError("disk")

            patch.setattr(download_fetch._PartFile, "write", broken)
        else:
            async def hang(*args, **kwargs):
                reached.set()
                await asyncio.sleep(60)

            patch.setattr(fetcher, "_save", hang)
            if answer == "timeout":
                patch.setattr(download_fetch, "DOWNLOAD_TIMEOUT", 0.5)
        if answer == "stopped":
            manager._enqueue(store.project.id, store.project_path, records, rid)
            await asyncio.wait_for(reached.wait(), 5)
            await manager.shutdown()
        else:
            await run(manager, store, records, rid)
    manager = DownloadManager(settings, {})
    manager.recover(store.root)
    assert (records.get(rid).state, records.get(rid).promised) == ("failed", "pdf")
    claimed = manager.claim_file(store.project_path, store.root, rid, "image.png")
    added = await manager.add_file(store.project.id, store.project_path, store.root, claimed, "image.png", "",
                                   chunks(b"\x89PNG\r\n\x1a\n"))
    assert (added.detected_type, added.warning) == ("png", "Expected a PDF, received a PNG image")


@pytest.mark.asyncio
async def test_a_file_that_cannot_be_checked_never_displaces_the_selected_one(tmp_path: Path) -> None:
    """As a first file it is taken without a warning (DL1-17)."""

    store, records, settings = project_with(tmp_path)
    manager = DownloadManager(settings, {}, fetcher=server_fetcher({"/a.docx": (200, {}, PAGE), "/b.docx": (404, {}, b"")}))
    first = await run(manager, store, records, request(records, "http://files.test/a.docx").id)
    records.update(first.id, converted_path="raw/files.test/a.html.md", convert_state="converted")
    charged, damaged = records.load().run_bytes, b"PK\x03\x04 damaged"
    claimed = manager.claim_file(store.project_path, store.root, first.id, "a.docx")
    with pytest.raises(StorageError, match="Could not check that this is a Word file; the earlier file is kept"):
        await manager.add_file(store.project.id, store.project_path, store.root, claimed, "a.docx", "", chunks(damaged))
    manager.drop_claim(store.root, first.id)
    kept = records.get(first.id)
    assert (kept.path, kept.warning, kept.converted_path) == (first.path, first.warning, "raw/files.test/a.html.md")
    assert kept.attempts[-1]["by"] == "you" and kept.attempts[-1]["result"].startswith("Could not check")
    assert records.load().run_bytes == charged and {p.name for p in (store.project_path / "raw/files.test").iterdir()} == {"a.html", "a.text.md"}
    failed = await run(manager, store, records, request(records, "http://files.test/b.docx").id)
    claimed = manager.claim_file(store.project_path, store.root, failed.id, "b.docx")
    added = await manager.add_file(store.project.id, store.project_path, store.root, claimed, "b.docx", "", chunks(damaged))
    assert (added.path, added.warning) == ("raw/files.test/b.docx", None)


@pytest.mark.asyncio
async def test_a_record_without_a_saved_type_is_judged_by_its_file_name(tmp_path: Path) -> None:
    store, records, settings = project_with(tmp_path)
    old = records.update(request(records, "http://files.test/view").id, state="downloaded",
                         path="raw/files.test/paper.pdf", detected_type="html", sha256="0", size=1)
    assert old.needs_file and old.promised == "pdf"


@pytest.mark.asyncio
async def test_a_second_mismatch_never_displaces_the_selected_file(tmp_path: Path) -> None:
    """The type a redirect named holds after a restart too (DL1-15)."""

    store, records, settings = project_with(tmp_path)
    routes = {"/view": (302, {"Location": "/paper.pdf"}, b""), "/paper.pdf": (200, {}, PAGE)}
    manager = DownloadManager(settings, {}, fetcher=server_fetcher(routes))
    first = await run(manager, store, records, request(records, "http://files.test/view", convert=False).id)
    assert (first.path, first.warning) == ("raw/files.test/paper.html", "Expected a PDF, received a web page")
    records.update(first.id, converted_path="raw/files.test/paper.html.md", convert_state="converted")
    charged, manager = records.load().run_bytes, DownloadManager(settings, {})
    for name, body, got in (("image.png", b"\x89PNG\r\n\x1a\n", "a PNG image"), ("again.pdf", PAGE, "a web page")):
        claimed = manager.claim_file(store.project_path, store.root, first.id, name)
        with pytest.raises(StorageError, match=f"Expected a PDF, received {got}; the earlier file is kept"):
            await manager.add_file(store.project.id, store.project_path, store.root, claimed, name, "", chunks(body))
        manager.drop_claim(store.root, first.id)  # as the route does
    kept = records.get(first.id)
    assert (kept.path, kept.warning, kept.converted_path) == (first.path, first.warning, "raw/files.test/paper.html.md")
    assert [(item["by"], item["result"]) for item in kept.attempts] == [
        ("direct", "Expected a PDF, received a web page"), ("you", "Expected a PDF, received a PNG image"),
        ("you", "Expected a PDF, received a web page")]
    assert {path.name for path in (store.project_path / "raw/files.test").iterdir()} == {"paper.html", "paper.text.md"}
    assert kept.text == first.text
    assert records.load().run_bytes == charged and records.load().reservations == {}
    claimed = manager.claim_file(store.project_path, store.root, first.id, "paper.pdf")
    done = await manager.add_file(store.project.id, store.project_path, store.root, claimed, "paper.pdf", "", chunks(PDF))
    assert (done.path, done.warning, done.converted_path) == ("raw/files.test/paper.pdf", None, None)


@pytest.mark.asyncio
async def test_a_retry_is_judged_by_the_type_the_first_redirect_named(tmp_path: Path) -> None:
    store, records, settings = project_with(tmp_path)
    routes = {"/view": (302, {"Location": "/paper.pdf"}, b""), "/paper.pdf": (500, {}, b""), "/login": (200, {}, PAGE)}
    manager = DownloadManager(settings, {}, fetcher=server_fetcher(routes))
    rid = request(records, "http://files.test/view").id
    assert (await run(manager, store, records, rid)).promised == "pdf"
    routes["/view"] = (302, {"Location": "/login"}, b"")
    record = await run(manager, store, records, rid)
    assert (record.warning, record.needs_file, record.expected) == ("Expected a PDF, received a web page", True, "pdf")


def test_a_file_kept_over_a_restart_offers_its_conversion(tmp_path: Path) -> None:
    _store, records, _settings = project_with(tmp_path)
    kept = [request(records, "http://files.test/p.pdf", convert=convert).id for convert in (True, False)]
    for rid in kept:
        records.update(rid, state="downloading", path="raw/files.test/p.html", sha256="0" * 64)
    records.recover()
    assert [(records.get(rid).state, records.get(rid).convert_state, records.get(rid).convert_reason) for rid in kept] == [
        ("downloaded", "failed", "interrupted by restart"), ("downloaded", None, None)]
