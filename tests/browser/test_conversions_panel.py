"""The Conversions panel shows the queue live and cancels from the page (design 2026-11-20)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import threading
from typing import Any

import pytest
from playwright.sync_api import expect

from app.coding import DownloadPolicy
from app.doc_convert import ConvertResult
from app.download_manager import DownloadTurn
from app.questions import prepare_spool
from tests.browser.conftest import LiveServer


class ThreadGatedConverter:
    """The Nth conversion finishes once the test thread has released N of them."""

    def __init__(self) -> None:
        self.calls = 0
        self.released = 0
        self.lock = threading.Lock()

    def release_one(self) -> None:
        with self.lock:
            self.released += 1

    async def __call__(self, staged, **kwargs):
        kwargs["on_limit"](486.0)
        number = self.calls
        self.calls += 1
        while True:
            with self.lock:
                if self.released > number:
                    break
            await asyncio.sleep(0.02)
        return ConvertResult("converted", None, b"# md\n", "pdf")


def server_loop(app: dict[str, Any]) -> asyncio.AbstractEventLoop:
    """The live server's event loop, read by a test-only route."""

    loops: list[asyncio.AbstractEventLoop] = []

    async def capture() -> dict[str, bool]:
        loops.append(asyncio.get_running_loop())
        return {"ok": True}

    app["app"].add_api_route("/test-only/loop", capture, methods=["GET"])
    return loops


def request_conversions(app: dict[str, Any], loop: asyncio.AbstractEventLoop, tmp_path: Path,
                        names: list[str]) -> None:
    manager = app["app"].state.download_manager
    store = app["store"]
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    for name in names:
        (store.project_path / name).write_bytes(b"%PDF-1.7 " + name.encode())

    async def start() -> None:
        prepare_spool(workspace, "convert", "requests", extra_names=("status.json",))
        turn = DownloadTurn(
            project_id=app["project_id"], project_root=store.project_path, store_root=store.root,
            temp_dir=workspace, auto_run=0, cycle=None, round_n=1, agent="1" * 32, agent_name="Alpha",
            session_id="1" * 32, policy=DownloadPolicy(convert=True), convert=True,
        )
        manager.begin_turn(turn)
        for index, name in enumerate(names, start=1):
            (turn.convert_spool / f"c{index}.json").write_text(json.dumps({"path": name}))
        manager.harvest(turn, final=True)
        await manager.stop_watch(turn)
        manager.end_turn(turn)

    asyncio.run_coroutine_threadsafe(start(), loop).result(10)


def settled(page: Any) -> None:
    """htmx 1.9.12 activates swapped content (the Cancel buttons) in a settle step
    about 20 ms after the swap: a click before then does nothing."""

    page.wait_for_function(
        "() => !document.querySelector('#conversions-list.htmx-settling, #conversions-list .htmx-added,"
        " #conversions-list .htmx-settling, #conversions-list.htmx-swapping')"
    )


@pytest.mark.browser
def test_the_queue_moves_live_and_cancels_from_the_panel(
    live_server: LiveServer, page: Any, tmp_path: Path
) -> None:
    app = live_server(["success"], tmp_path)
    loops = server_loop(app)
    assert page.request.get(f"{app['base_url']}/test-only/loop").ok
    converter = ThreadGatedConverter()
    app["app"].state.download_manager.converter = converter
    page.goto(f"{app['base_url']}/projects/Verify/chat")
    expect(page.locator("#conversions-panel")).to_be_attached(timeout=10_000)

    request_conversions(app, loops[0], tmp_path, ["a.pdf", "b.pdf", "c.pdf"])

    first, second, third = (page.locator(f"#conversion-C{n}") for n in (1, 2, 3))
    expect(page.locator("#conversions-panel")).to_have_attribute("open", "", timeout=10_000)
    expect(first.locator(".conversion-state")).to_have_text("converting", timeout=10_000)
    expect(first).to_contain_text("time limit 8:06")
    expect(second).to_contain_text("Position 1 in the queue")
    expect(third).to_contain_text("Position 2 in the queue")
    expect(page.locator("#conversions-summary")).to_contain_text("1 converting, 2 queued")
    clock = first.locator("[data-elapsed]")
    shown = clock.text_content()
    expect(clock).not_to_have_text(shown, timeout=5_000)  # it ticks without a refresh

    settled(page)
    third.get_by_role("button", name="Cancel").click()
    expect(third.locator(".conversion-state")).to_have_text("cancelled", timeout=5_000)
    expect(third).to_contain_text("cancelled by the user")

    converter.release_one()
    expect(first.locator(".conversion-state")).to_have_text("converted", timeout=10_000)
    expect(second.locator(".conversion-state")).to_have_text("converting", timeout=10_000)
    expect(second).to_contain_text("time limit 8:06")  # its last change before the click

    dialogs: list[str] = []
    page.once("dialog", lambda dialog: (dialogs.append(dialog.message), dialog.accept()))
    settled(page)
    second.get_by_role("button", name="Cancel").click()
    expect(second.locator(".conversion-state")).to_have_text("cancelled", timeout=10_000)
    assert dialogs == ["Stop converting b.pdf? The work done so far is lost."]
    expect(page.locator("#conversions-summary")).to_have_text("Conversions")


@pytest.mark.browser
@pytest.mark.parametrize("width", [1400, 900])
def test_the_conversions_panel_sits_between_downloads_and_the_files(
    live_server: LiveServer, page: Any, tmp_path: Path, width: int
) -> None:
    app = live_server(["success"], tmp_path)
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(f"{app['base_url']}/projects/Verify/chat")
    downloads = page.locator("#downloads-panel").bounding_box()
    conversions = page.locator("#conversions-panel").bounding_box()
    files = page.locator(".workspace-files").bounding_box()
    browser = page.locator("#file-browser-host").bounding_box()
    timeline = page.locator("#chat-timeline-frame").bounding_box()
    assert conversions["x"] >= timeline["x"] + timeline["width"]  # right of the reading column
    assert files["x"] - 1 <= conversions["x"]
    assert conversions["x"] + conversions["width"] <= files["x"] + files["width"] + 1
    assert downloads["y"] + downloads["height"] <= conversions["y"] + 1
    assert conversions["y"] + conversions["height"] <= browser["y"] + 1


@pytest.mark.browser
@pytest.mark.parametrize("rerender", [True, False])
def test_a_refused_cancel_pops_up_once_and_only_as_a_pop_up(
    live_server: LiveServer, page: Any, tmp_path: Path, rerender: bool
) -> None:
    """The pop-up comes from the request itself (loadend), so it survives a list
    re-render that detaches the button; the page-level error handler skips panel
    buttons, so an attached one is not also shown as a chat error."""

    from app.convert_store import ConversionStore

    app = live_server(["success"], tmp_path)
    # Recorded after start-up recovery, with no job behind it: Cancel is refused (409).
    ConversionStore(app["store"].root).add("a.pdf", request="c1.json", auto_run=0, round_n=1, agent="1" * 32)
    dialogs: list[str] = []
    page.on("dialog", lambda dialog: (dialogs.append(dialog.message), dialog.dismiss()))
    held: list[Any] = []
    page.route("**/conversions/C1/cancel", lambda route: held.append(route))
    page.goto(f"{app['base_url']}/projects/Verify/chat")
    expect(page.locator("#conversion-C1 .conversion-state")).to_have_text("queued", timeout=10_000)
    settled(page)

    page.locator("#conversion-C1").get_by_role("button", name="Cancel").click()
    for _ in range(200):
        if held:
            break
        page.wait_for_timeout(50)
    assert held, "the Cancel request never left the page"
    if rerender:
        page.evaluate("() => { window.listSwaps = 0; document.addEventListener('htmx:afterSwap', e => {"
                      " if (e.detail.target.id === 'conversions-list') window.listSwaps += 1; }); }")
        page.evaluate("() => htmx.trigger(document.getElementById('conversions-refresh'), 'conversions-changed')")
        page.wait_for_function("() => window.listSwaps > 0")  # the Cancel button is now detached
    held[0].continue_()

    for _ in range(200):
        if dialogs:
            break
        page.wait_for_timeout(50)
    page.wait_for_timeout(500)  # a second pop-up or a chat error would come within this
    assert dialogs == ["C1 has nothing to cancel: it is queued"]
    assert page.locator("#chat-errors").inner_text().strip() == ""


@pytest.mark.browser
def test_manual_from_files(live_server, page, tmp_path):
    app = live_server(["success"], tmp_path)
    (app["store"].project_path / "report.docx").write_bytes(b"example")

    async def fake(staged, **kwargs):
        return ConvertResult("converted", None, b"Manual output", "docx")

    app["app"].state.download_manager.converter = fake
    page.goto(f"{app['base_url']}/projects/Verify/chat")
    page.wait_for_function("""() => document.querySelector('[data-manual-convert]') &&
        !document.querySelector('#file-browser-host .htmx-added, #file-browser-host .htmx-settling, #file-browser-host.htmx-settling')""")
    page.locator(".file-entry").filter(has_text="report.docx").locator("[data-manual-convert]").click(timeout=5000)
    expect(page.locator("#conversions-panel")).to_have_attribute("open", "")
    expect(page.locator("#conversion-C1")).to_contain_text("Project file")
    expect(page.locator("#conversion-C1 .conversion-state")).to_have_text("converted")


@pytest.mark.browser
@pytest.mark.parametrize("bits", [128, 256])
@pytest.mark.parametrize("download", [False, True])
def test_unlock_real_pdf(live_server, page, tmp_path, unlock_pack, bits, download):
    import hashlib
    import secrets
    from app.convert_store import ConversionStore
    from app.download_store import DownloadStore
    from scripts.check_light_converter import pdf_fixture
    from tests.test_routes_downloads import add

    app = live_server(["success"], tmp_path)
    store = app["store"]
    relative = "raw/locked.pdf" if download else "locked.pdf"
    source = store.project_path / relative
    source.parent.mkdir(exist_ok=True)
    original = pdf_fixture(bits, "locked").read_bytes()
    source.write_bytes(original)
    if download:
        records = DownloadStore(store.root)
        record = add(records, "https://example.org/doc")
        records.update(record.id, state="downloaded", path=relative, convert=True,
                       sha256="a"*64, convert_state="failed", convert_reason="previous attempt")
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{app['base_url']}/projects/Verify/chat")
    panel = page.locator("#conversions-panel")
    panel.evaluate("p => p.open = true")
    row = page.locator("#conversion-D1" if download else "#conversion-C1")
    if download:
        row.get_by_role("button", name="Retry").click()
    else:
        page.wait_for_function("""() => document.querySelector('[data-manual-convert]') &&
            !document.querySelector('#file-browser-host .htmx-added, #file-browser-host .htmx-settling')""")
        page.locator(".file-entry").filter(has_text=source.name).locator("[data-manual-convert]").click()
    expect(row).to_contain_text("Password required", timeout=20000)
    dialog = page.locator("#pdf-unlock")
    field = dialog.locator("input")
    canary = secrets.token_hex(18)
    for password, result in ((canary, "Incorrect password"), ("fixture only", "converted")):
        settled(page)
        row.locator("[data-pdf-unlock]").click()
        expect(field).to_be_focused()
        field.fill(password)
        page.evaluate("htmx.trigger('#conversions-refresh', 'conversions-changed')")
        dialog.locator("[data-submit]").click()
        expect(dialog).not_to_be_visible()
        assert not field.input_value()
        expect(row).to_contain_text(result, timeout=20000)
    if download:
        saved = records.get("D1")
        assert saved.sha256 == "a"*64
        output = saved.converted_path
    else:
        saved = ConversionStore(store.root).load()[0]
        assert saved.source_sha256 == hashlib.sha256(original).hexdigest()
        output = saved.output
    assert b"checks that the PDF models load" in (store.project_path / output).read_bytes()
    assert source.read_bytes() == original
    persisted = page.evaluate("JSON.stringify([localStorage,sessionStorage,history.state])")
    assert not (canary in persisted or canary in page.content())
    assert not any(canary.encode() in p.read_bytes() for p in tmp_path.rglob("*") if p.is_file() and not p.is_symlink())


@pytest.mark.browser
def test_unlock_dialog_refusals_and_navigation(live_server, page, tmp_path, unlock_pack):
    from app.convert_store import ConversionStore
    app = live_server(["success"], tmp_path)
    records = ConversionStore(app["store"].root)
    row = records.add("file.pdf", request="", agent="", auto_run=0, round_n=None, manual=True)
    records.update(row.id, state="failed", reason="Password required", source_sha256="a"*64)
    page.goto(f"{app['base_url']}/projects/Verify/chat")
    page.locator("#conversions-panel").evaluate("p => p.open = true")
    opener = page.locator("[data-pdf-unlock]")
    dialog = page.locator("#pdf-unlock")
    field = dialog.locator("input")
    submit = dialog.locator("[data-submit]")
    opener.click()
    field.fill("unsent")
    # The browser restores focus before the deferred dialog close event.
    # Verify erasure in the same turn as cancellation, before that event.
    assert dialog.evaluate("""dialog => {
        dialog.querySelector('[data-cancel]').click();
        return !dialog.open && !dialog.querySelector('input').value;
    }""")
    expect(opener).to_be_focused()
    opener.click()
    field.fill("unsent")
    assert dialog.evaluate("""dialog => {
        dialog.dispatchEvent(new Event('cancel'));
        return !dialog.querySelector('input').value;
    }""")
    page.keyboard.press("Escape")
    expect(dialog).not_to_be_visible()
    expect(opener).to_be_focused()
    opener.click()
    held = []
    page.route("**/conversions/C1/unlock", lambda route: held.append(route))
    for status, body, message in [
        (409, "busy", "Another conversion"), (409, "changed", "file changed"),
        (409, "stale", "Reopen"), (409, "disabled", "unavailable"), (409, "pack", "active PDF"),
        (409, "arbitrary body", "Check the conversion"), (403, "", "locally"),
        (415, "", "format"), (422, "", "512"),
    ]:
        field.fill("fixture only")
        submit.click()
        expect(submit).to_be_disabled()
        assert not field.input_value()
        for _ in range(100):
            if held:
                break
            page.wait_for_timeout(20)
        held.pop().fulfill(status=status, body=body)
        expect(dialog.locator('[role="status"]')).to_contain_text(message)
        assert "arbitrary body" not in dialog.inner_text()
        expect(submit).to_be_enabled()
    field.fill("unsent")
    page.goto(f"{app['base_url']}/settings/converter")
    page.go_back()
    assert not field.input_value()
