import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote
from fastapi.testclient import TestClient
from app.coding import DownloadPolicy
from app.config import Settings
from app.doc_convert import ConvertResult
from app.download_manager import DownloadTurn
from app.questions import prepare_spool
from app.download_store import DownloadStore
from app.main import create_app
from app.storage import ProjectStore, RegistryStore
from tests.platform_marks import converter_not_qualified

LOCAL = ("127.0.0.1", 5000)


def downloads_app(tmp_path: Path):
    settings = Settings(home=tmp_path / "home", run_timeout=2)
    project_dir = tmp_path / "project"; project_dir.mkdir()
    project = RegistryStore(settings.home).register("Research", project_dir)
    app = create_app(settings_override=settings,
                     provider_commands={"claude": "/missing/claude", "codex": "/missing/codex"})
    return app, project, DownloadStore(ProjectStore(project).root)

def add(store, url, flags=(), state=None):
    record = store.add(url, purpose="<b>why</b>", filename=None, flags=list(flags), auto_run=1,
                       cycle=1, round_n=1, agent="a" * 32, agent_name="Alpha", folder="raw")
    return store.update(record.id, state=state) if state else record

def base(project): return f"/projects/{quote(project.name, safe='')}"

def test_the_panel_masks_flagged_urls_and_escapes_purpose(tmp_path):
    app, project, store = downloads_app(tmp_path)
    add(store, "https://a.org/x?k=ghp_" + "A1b2" * 9, flags=["secret"])
    add(store, "https://arxiv.org/pdf/1", state="awaiting")
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        panel = client.get(f"{base(project)}/downloads")
    assert "ghp_" not in panel.text and "a.org" not in panel.text and "(URL hidden)" in panel.text
    assert "&lt;b&gt;why&lt;/b&gt;" in panel.text and "https://arxiv.org/pdf/1" in panel.text
    assert "1 awaiting" in panel.text

def test_full_url_reveal_is_loopback_only(tmp_path):
    app, project, store = downloads_app(tmp_path)
    add(store, "https://a.org/x?k=secret-value", flags=["secret"])
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        assert "secret-value" in client.get(f"{base(project)}/downloads/D1/url").text
    with TestClient(app, base_url="http://localhost", client=("192.168.1.9", 5000)) as client:
        assert client.get(f"{base(project)}/downloads/D1/url").status_code == 403

def test_refuse_then_allow_is_rejected(tmp_path):
    app, project, store = downloads_app(tmp_path)
    add(store, "https://arxiv.org/pdf/1", state="awaiting")
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        assert client.post(f"{base(project)}/downloads/D1/refuse").status_code == 200
        response = client.post(f"{base(project)}/downloads/D1/allow")
    assert response.status_code == 409 and "refused by you" in response.text

def test_actions_need_loopback(tmp_path):
    app, project, store = downloads_app(tmp_path)
    add(store, "https://arxiv.org/pdf/1", state="awaiting")
    with TestClient(app, base_url="http://localhost", client=("192.168.1.9", 5000)) as client:
        assert client.post(f"{base(project)}/downloads/D1/approve").status_code == 403
    assert store.get("D1").state == "awaiting"


def test_unknown_or_malformed_ids_are_not_found(tmp_path):
    app, project, _store = downloads_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        assert client.get(f"{base(project)}/downloads/D9/url").status_code == 404
        assert client.get(f"{base(project)}/downloads/x/url").status_code == 404
        assert client.post(f"{base(project)}/downloads/D9/approve").status_code == 404


def test_the_reveal_returns_the_model_note(tmp_path):
    app, project, store = downloads_app(tmp_path)
    record = add(store, "https://a.org/x.pdf")
    store.update(record.id, state="refused", reason="flagged by model check", masked=True,
                 check_note="looks like a token")
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        panel = client.get(f"{base(project)}/downloads").text
        reveal = client.get(f"{base(project)}/downloads/D1/url").text
    assert "looks like a token" not in panel and "a.org" not in panel
    assert "https://a.org/x.pdf" in reveal and "looks like a token" in reveal


def test_awaiting_requests_come_first_then_newest(tmp_path):
    app, project, store = downloads_app(tmp_path)
    add(store, "https://arxiv.org/pdf/1", state="awaiting")
    add(store, "https://arxiv.org/pdf/2", state="failed")
    add(store, "https://arxiv.org/pdf/3", state="awaiting")
    add(store, "https://arxiv.org/pdf/4", state="downloaded")
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        panel = client.get(f"{base(project)}/downloads").text
    order = [panel.index(f'id="download-D{n}"') for n in (3, 1, 4, 2)]
    assert order == sorted(order)


def test_unreadable_records_do_not_break_the_chat_page(tmp_path):
    app, project, store = downloads_app(tmp_path)
    store.path.parent.mkdir(parents=True, exist_ok=True)
    store.path.write_text("{")
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        chat = client.get(f"{base(project)}/chat")
        panel = client.get(f"{base(project)}/downloads")
    assert chat.status_code == 200 and panel.status_code == 200
    assert "Download records are unreadable" in chat.text

def test_every_rendering_of_the_list_carries_the_store_epoch(tmp_path):
    # Without it the first stream event looks like a new records file and
    # replaces the list while the user may be clicking in it.
    app, project, store = downloads_app(tmp_path)
    add(store, "https://arxiv.org/pdf/1", state="awaiting")
    stamp = f'data-revision="{store.load().revision}" data-epoch="{store.load().epoch}"'
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        pages = [client.get(f"{base(project)}/{path}").text for path in ("chat", "downloads", "downloads/list")]
    assert all(stamp in page for page in pages)


def test_the_empty_panel_points_to_the_general_tab(tmp_path):
    app, project, _store = downloads_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        listing = client.get(f"{base(project)}/downloads/list").text
    assert "Delibra downloads are off for this project (Settings → General)." in listing


def test_the_conversions_list_links_the_markdown_and_the_downloads_list_does_not_list_it(tmp_path):
    from app.convert_store import ConversionStore

    app, project, store = downloads_app(tmp_path)
    conversions = ConversionStore(store.root)
    record = conversions.add("a.pdf", request="c1.json", auto_run=0, round_n=1, agent="a" * 32)
    conversions.update(record.id, state="converted", output="raw/converted/a.pdf.md", source_sha256="f" * 64)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        pages = [client.get(f"{base(project)}/{path}").text for path in ("conversions/list", "chat")]
        downloads = client.get(f"{base(project)}/downloads/list").text
    for page in pages:  # the list and the chat page that embeds it
        assert 'id="conversion-C1"' in page and "<code>a.pdf</code>" in page
        assert "/files/view?path=raw%2Fconverted%2Fa.pdf.md" in page
    assert "conversion-C1" not in downloads


def test_download_conversions_are_listed_with_the_requested_files(tmp_path):
    app, project, store = downloads_app(tmp_path)
    record = add(store, "https://arxiv.org/pdf/1")
    store.update(record.id, state="downloaded", path="raw/arxiv.org/1.pdf", convert=True,
                 convert_state="converted", converted_path="raw/arxiv.org/1.pdf.md")
    add(store, "https://arxiv.org/pdf/2", state="downloaded")  # conversion off: not listed
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        listing = client.get(f"{base(project)}/conversions/list").text
    assert 'id="conversion-D1"' in listing and "<code>raw/arxiv.org/1.pdf</code>" in listing
    assert "/files/view?path=raw%2Farxiv.org%2F1.pdf.md" in listing
    assert 'id="conversion-D2"' not in listing


def test_a_conversion_change_makes_the_conversions_revision_newer(tmp_path):
    import re
    from app.convert_store import ConversionStore

    app, project, store = downloads_app(tmp_path)
    add(store, "https://arxiv.org/pdf/1")
    conversions = ConversionStore(store.root)

    def shown(client, path="conversions/list"):
        text = client.get(f"{base(project)}/{path}").text
        return int(re.search(r'data-revision="(\d+)"', text).group(1)), re.search(r'data-epoch="([^"]*)"', text).group(1)

    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        before, epoch = shown(client)
        downloads_before = shown(client, "downloads/list")
        record = conversions.add("a.pdf", request="c1.json", auto_run=0, round_n=1, agent="a" * 32)
        added, epoch_added = shown(client)
        conversions.update(record.id, state="failed", reason="x")
        updated, epoch_updated = shown(client)
        downloads_after = shown(client, "downloads/list")
    assert before < added < updated
    assert epoch_added == epoch_updated
    assert downloads_before == downloads_after  # the Downloads list does not refresh for it


def test_unreadable_conversion_records_are_named_in_the_conversions_panel(tmp_path):
    app, project, store = downloads_app(tmp_path)
    (store.root / "downloads").mkdir(parents=True, exist_ok=True)
    (store.root / "downloads" / "conversions.json").write_text("{")
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        pages = [client.get(f"{base(project)}/{path}").text for path in ("conversions/list", "chat")]
    for page in pages:
        assert "Conversion records are unreadable (<code>.delibra/downloads/conversions.json</code>)" in page


class GatedConverter:
    def __init__(self) -> None:
        self.release = asyncio.Event()
        self.started = asyncio.Event()

    async def __call__(self, staged, **kwargs):
        self.started.set()
        await self.release.wait()
        return ConvertResult("converted", None, b"# md\n", "pdf")


def start_conversions(client, app, project, tmp_path: Path, *names: str, wait: bool = True,
                      converter: GatedConverter | None = None) -> GatedConverter:
    """Request `names` in a chat turn, in the server's loop; returns once the first
    converts (or at once, `wait=False`)."""

    manager = app.state.download_manager
    converter = converter or GatedConverter()
    project_dir = ProjectStore(project).project_path
    for name in names:
        (project_dir / name).write_bytes(b"%PDF-1.7 " + name.encode())
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    async def start() -> None:
        manager.converter = converter
        prepare_spool(workspace, "convert", "requests", extra_names=("status.json",))
        turn = DownloadTurn(
            project_id=project.id, project_root=project_dir, store_root=ProjectStore(project).root,
            temp_dir=workspace, auto_run=0, cycle=None, round_n=1, agent="a" * 32, agent_name="Alpha",
            session_id="a" * 32, policy=DownloadPolicy(convert=True), convert=True,
        )
        manager.begin_turn(turn)
        for index, name in enumerate(names, start=1):
            (turn.convert_spool / f"c{index}.json").write_text(json.dumps({"path": name}))
        manager.harvest(turn, final=True)
        if wait:
            await converter.started.wait()
        await manager.stop_watch(turn)
        manager.end_turn(turn)

    client.portal.call(start)
    return converter


def test_the_conversions_list_shows_the_queue(tmp_path):
    app, project, _store = downloads_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        converter = start_conversions(client, app, project, tmp_path, "a.pdf", "b.pdf")
        listing = client.get(f"{base(project)}/conversions/list").text
        client.portal.call(converter.release.set)
        client.portal.call(app.state.download_manager.idle)
        done = client.get(f"{base(project)}/conversions/list").text
    running = listing[listing.index('id="conversion-C1"'):listing.index('id="conversion-C2"')]
    queued = listing[listing.index('id="conversion-C2"'):]
    assert "data-elapsed=" in running and "Converting" in running
    assert "Position 1" in queued and "data-elapsed=" not in queued
    assert listing.count('/cancel"') == 2
    assert "/cancel" not in done and "Converting" not in done


def test_cancel_ends_a_queued_conversion(tmp_path):
    from app.convert_store import ConversionStore

    app, project, store = downloads_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        converter = start_conversions(client, app, project, tmp_path, "a.pdf", "b.pdf")
        response = client.post(f"{base(project)}/conversions/C2/cancel")
        states = {r.id: (r.state, r.reason) for r in ConversionStore(store.root).load()}
        client.portal.call(converter.release.set)
        client.portal.call(app.state.download_manager.idle)
    assert response.status_code == 200 and 'id="conversions-list"' in response.text
    assert states == {"C1": ("converting", None), "C2": ("cancelled", "cancelled by the user")}


def test_cancel_needs_this_machine_and_the_same_origin(tmp_path):
    from app.convert_store import ConversionStore

    app, project, store = downloads_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        converter = start_conversions(client, app, project, tmp_path, "a.pdf", "b.pdf")
        lan = TestClient(app, base_url="http://localhost", client=("192.168.1.9", 5000))
        from_lan = lan.post(f"{base(project)}/conversions/C2/cancel")
        cross_site = client.post(f"{base(project)}/conversions/C2/cancel",
                                 headers={"Origin": "http://evil.example"})
        states = [r.state for r in ConversionStore(store.root).load()]
        client.portal.call(converter.release.set)
        client.portal.call(app.state.download_manager.idle)
    assert (from_lan.status_code, cross_site.status_code) == (403, 403)
    assert states == ["converting", "queued"]


def test_cancel_refuses_unknown_malformed_and_finished_conversions(tmp_path):
    from app.convert_store import ConversionStore

    app, project, store = downloads_app(tmp_path)
    conversions = ConversionStore(store.root)
    done = conversions.add("a.pdf", request="c1.json", auto_run=0, round_n=1, agent="a" * 32)
    conversions.update(done.id, state="converted", output="raw/converted/a.pdf.md")
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        finished = client.post(f"{base(project)}/conversions/C1/cancel")
        unknown = [client.post(f"{base(project)}/conversions/{cid}/cancel").status_code
                   for cid in ("C9", "D9", "X1", "C0", "c1")]
    assert finished.status_code == 409 and "C1 has nothing to cancel: it is converted" in finished.text
    assert unknown == [404] * 5


def test_the_downloads_panel_sits_in_the_right_column_above_the_files(tmp_path):
    app, project, _store = downloads_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        page = client.get(f"{base(project)}/chat").text
    files = page.index('class="workspace-files"')
    assert files < page.index('id="downloads-panel"') < page.index('id="file-browser-host"')



def test_shown_paths_lose_control_characters():
    from app.routes.conversions import plain_text

    assert plain_text("a\nb\tc\x1b[2J‮d.pdf") == "a b c [2J d.pdf"


def test_a_project_cannot_cancel_another_projects_conversion_with_the_same_id(tmp_path):
    from app.convert_store import ConversionStore

    app, project, store = downloads_app(tmp_path)
    other_dir = tmp_path / "other"; other_dir.mkdir()
    other = RegistryStore(tmp_path / "home").register("Other", other_dir)
    for name in ("x.pdf", "y.pdf"):  # its own C1 and C2 (startup recovery fails them: nothing runs)
        ConversionStore(ProjectStore(other).root).add(name, request="c.json", auto_run=0, round_n=1, agent="b" * 32)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        converter = start_conversions(client, app, project, tmp_path, "a.pdf", "b.pdf")
        response = client.post(f"{base(other)}/conversions/C2/cancel")
        states = [r.state for r in ConversionStore(store.root).load()]
        client.portal.call(converter.release.set)
        client.portal.call(app.state.download_manager.idle)
    assert response.status_code == 409 and "C2 has nothing to cancel: it is failed" in response.text
    assert states == ["converting", "queued"]  # project A's C2 still waits


def test_queued_conversions_say_when_a_models_action_holds_the_converter(tmp_path):
    app, project, _store = downloads_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        manager = app.state.download_manager
        released, held = asyncio.Event(), asyncio.Event()

        async def models_action() -> None:
            async with manager.conversion_slot():
                held.set()
                await released.wait()

        client.portal.start_task_soon(models_action)
        client.portal.call(held.wait)
        converter = start_conversions(client, app, project, tmp_path, "a.pdf", wait=False)
        busy = client.get(f"{base(project)}/conversions/list").text
        client.portal.call(released.set)
        client.portal.call(converter.started.wait)
        running = client.get(f"{base(project)}/conversions/list").text
        client.portal.call(converter.release.set)
        client.portal.call(manager.idle)
    assert "busy with a converter model update" in busy
    assert "busy with a converter model update" not in running


def test_retry_converts_a_cancelled_download_again_from_this_machine_only(tmp_path):
    app, project, store = downloads_app(tmp_path)
    project_dir = ProjectStore(project).project_path
    (project_dir / "raw").mkdir()
    (project_dir / "raw" / "paper.pdf").write_bytes(b"%PDF-1.7 x")
    record = add(store, "https://arxiv.org/pdf/1")
    store.update(record.id, state="downloaded", path="raw/paper.pdf", convert=True,
                 convert_state="cancelled", convert_reason="cancelled by the user")
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        listing = client.get(f"{base(project)}/conversions/list").text
        lan = TestClient(app, base_url="http://localhost", client=("192.168.1.9", 5000))
        from_lan = lan.post(f"{base(project)}/conversions/D1/retry")
        converter = GatedConverter()
        converter.release.set()
        app.state.download_manager.converter = converter
        retried = client.post(f"{base(project)}/conversions/D1/retry")
        client.portal.call(app.state.download_manager.idle)
        again = client.post(f"{base(project)}/conversions/D1/retry")
        malformed = client.post(f"{base(project)}/conversions/C1/retry")
    assert '/conversions/D1/retry"' in listing
    assert from_lan.status_code == 403
    assert retried.status_code == 200 and 'id="conversion-D1"' in retried.text
    assert store.get("D1").convert_state == "converted"
    assert again.status_code == 409 and "no cancelled or failed conversion" in again.text
    assert malformed.status_code == 404


def test_a_cancelled_running_conversion_shows_cancelling_until_it_ends(tmp_path):
    app, project, _store = downloads_app(tmp_path)
    finish = asyncio.Event()

    class SlowToStop(GatedConverter):
        async def __call__(self, staged, **kwargs):
            self.started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await finish.wait()  # the worker takes a while to end
                raise

    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        manager = app.state.download_manager
        start_conversions(client, app, project, tmp_path, "a.pdf", converter=SlowToStop())
        client.portal.start_task_soon(manager.cancel_conversion, ProjectStore(project).root, "C1")
        for _ in range(500):  # the cancel task's first step marks the job
            cancelling = client.get(f"{base(project)}/conversions/list").text
            if "Cancelling" in cancelling:
                break
        client.portal.call(finish.set)
        client.portal.call(manager.idle)
        ended = client.get(f"{base(project)}/conversions/list").text
    row = cancelling[cancelling.index('id="conversion-C1"'):]
    assert "Cancelling…" in row and "/cancel" not in row
    assert "Cancelling…" not in ended and 'conversion-cancelled' in ended


def test_retry_is_refused_while_document_conversion_is_off(tmp_path):
    from app.coding import DownloadPolicy as Policy

    app, project, store = downloads_app(tmp_path)
    project_store = ProjectStore(project)
    policy = project_store.coding_policy()
    policy.downloads = Policy(enabled=True, folder="raw", convert=False)
    project_store.replace_coding_policy(policy)
    record = add(store, "https://arxiv.org/pdf/1")
    store.update(record.id, state="downloaded", path="raw/paper.pdf", convert=True,
                 convert_state="cancelled", convert_reason="cancelled by the user")
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        listing = client.get(f"{base(project)}/conversions/list").text
        response = client.post(f"{base(project)}/conversions/D1/retry")
    assert 'id="conversion-D1"' in listing and "/retry" not in listing
    assert response.status_code == 409 and "Document conversion is off for this project" in response.text
    assert store.get("D1").convert_state == "cancelled"


def test_on_linux_a_saved_conversion_switch_offers_no_retry_and_names_the_os(tmp_path, monkeypatch):
    """Ubuntu U1: `convert` stays saved (on by default); the converter cannot run on Linux."""

    app, project, store = downloads_app(tmp_path)
    assert ProjectStore(project).coding_policy().downloads.convert is True
    record = add(store, "https://arxiv.org/pdf/1")
    store.update(record.id, state="downloaded", path="raw/paper.pdf", convert=True,
                 convert_state="failed", convert_reason="timed out")
    monkeypatch.setattr("app.platform_support.current_system", lambda: "linux")
    converter_not_qualified(monkeypatch)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        listing = client.get(f"{base(project)}/conversions/list").text
        response = client.post(f"{base(project)}/conversions/D1/retry")
    assert 'id="conversion-D1"' in listing and "/retry" not in listing
    assert response.status_code == 409 and "The document converter is not available on Linux yet" in response.text
    assert store.get("D1").convert_state == "failed"
    assert ProjectStore(project).coding_policy().downloads.convert is True


def test_manual_conversion_validates_local_file(tmp_path, monkeypatch):
    from app.convert_store import ConversionStore
    app, project, _ = downloads_app(tmp_path)
    store = ProjectStore(project)
    source = store.project_path / "view"
    source.write_bytes(b"%PDF-1.7 raw")
    (store.project_path / "link").symlink_to(source)
    (store.project_path / "dir").mkdir()
    path = base(project) + "/conversions/manual"
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        converter = GatedConverter()
        app.state.download_manager.converter = converter
        for name in ("", "link", "dir", ".delibra/config.json", "../view", "/view", "a"*1025):
            assert client.post(path, data={"path": name}).status_code == 422
        for data in ({"path": ["view", "view"]}, {"path": "view", "output": "view"}):
            assert client.post(path, data=data).status_code == 422
        assert client.post(path, data={"path": "view"}, headers={"Origin": "https://example.org"}).status_code == 403
        lan = TestClient(app, base_url="http://localhost", client=("192.0.2.1", 5000))
        assert lan.post(path, data={"path": "view"}).status_code == 403
        result = client.post(path, data={"path": "view"})
        try:
            assert result.status_code == 200 and "Project file" in result.text
            assert client.post(path, data={"path": "view"}).status_code == 409
        finally:
            client.portal.call(converter.release.set)
        client.portal.call(app.state.download_manager.idle)
        assert client.post(path, data={"path": "view"}).status_code == 200
        client.portal.call(app.state.download_manager.idle)
        first, second = ConversionStore(store.root).load()
        assert first.manual and second.state == "converted" and "reused" in second.reason
        assert source.read_bytes() == b"%PDF-1.7 raw"
        policy = store.coding_policy()
        policy.downloads = DownloadPolicy(convert=False)
        store.replace_coding_policy(policy)
        assert client.post(path, data={"path": "view"}).status_code == 409

def test_unlock_is_local_before_reading_a_secret(tmp_path):
    app, project, _ = downloads_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=("192.0.2.1", 5000)) as client:
        response = client.post(base(project) + "/conversions/C1/unlock",
                               content=b"fixture only", headers={"Content-Type": "application/octet-stream"})
    assert response.status_code == 403
    assert "fixture only" not in response.text


def test_unlock_rejections_and_immediate_admission(tmp_path):
    import hashlib
    import re
    import threading
    from app.convert_store import ConversionStore
    app, project, _ = downloads_app(tmp_path)
    store = ProjectStore(project)
    records = ConversionStore(store.root)
    source = store.project_path / "locked"
    source.write_bytes(b"%PDF-1.7 sample")
    row = records.add("locked", request="", agent="", auto_run=0, round_n=None, manual=True)
    records.update(row.id, state="failed", source_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
                   reason="Password required")
    path = base(project) + "/conversions/C1/unlock"
    started = threading.Event()
    gate = asyncio.Event()
    buffers = []

    async def fake(staged, pdf_secret, **kwargs):
        buffers.append(pdf_secret)
        started.set()
        await gate.wait()
        return ConvertResult("converted", None, b"plain", "pdf")

    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        manager = app.state.download_manager
        manager.converter = fake
        listing = client.get(base(project) + "/conversions/list").text
        revision = re.search(r'data-revision="([a-f0-9]{64})"', listing)[1]
        headers = {"Content-Type": "application/octet-stream", "X-Conversion-Revision": revision}
        for body in (b"", b"x"*513, b"\xff"):
            assert client.post(path, headers=headers, content=body).status_code == 422
        for extra, code in (({"Content-Type": "text/plain"}, 415), ({"Origin": "https://example.org"}, 403),
                            ({"X-Conversion-Revision": "0"*64}, 409)):
            assert client.post(path, headers=headers | extra, content=b"x").status_code == code
        assert client.post(path+"?x=y", headers=headers, content=b"x").status_code == 422
        assert not buffers
        slot = manager.conversion_slot()
        client.portal.call(slot.__aenter__)
        try:
            assert client.post(path, headers=headers, content=b"x").text == "busy"
        finally:
            client.portal.call(slot.__aexit__, None, None, None)
        response = client.post(path, headers=headers, content=b" valid ")
        try:
            assert response.status_code == 202 and not response.content and response.headers["cache-control"] == "no-store"
            assert started.wait(5)
            assert buffers == [b" valid "]
            assert client.post(path, headers=headers, content=b"x").status_code == 409
        finally:
            client.portal.call(gate.set)
        client.portal.call(manager.idle)
        assert len(buffers) == 1 and not any(buffers[0]) and not manager.converting()
        done = records.load()[0]
        assert done.state == "converted" and (store.project_path / done.output).read_bytes() == b"plain"


def test_unlock_access_redaction():
    import logging
    from app.main import QuietPollFilter
    path = "/projects/p/conversions/D1/unlock"
    args = ("local", "POST", path+"?test", "1.1", 422)
    record = logging.LogRecord("access", logging.INFO, "", 1, "", args, None)
    assert QuietPollFilter().filter(record)
    assert record.args == ("local", "POST", path, "1.1", 422)


def test_unlock_download_agent_guidance(tmp_path):
    from app.download_store import render_status
    _, _, store = downloads_app(tmp_path)
    row = add(store, "https://example.org/doc", state="downloaded")
    for reason in ("Password required", "Incorrect password", "unrelated", None):
        saved = store.update(row.id, convert_state="failed" if reason else "converted", convert_reason=reason)
        status = render_status([saved]).decode()
        assert ("Never request the password" in status) == (reason in ("Password required", "Incorrect password"))
        assert store.get(row.id).convert_reason == reason


def test_unlock_replacement_skips_secret_and_preserves_download_hash(tmp_path, unlock_pack):
    import hashlib
    import re
    from scripts.check_light_converter import pdf_fixture
    app, project, records = downloads_app(tmp_path)
    src = ProjectStore(project).project_path / "raw/view"
    src.parent.mkdir()
    original, other = [pdf_fixture(bits, "locked").read_bytes() for bits in (128, 256)]
    digest = hashlib.sha256(original).hexdigest()
    rec = add(records, "https://example.org/paper")
    records.update(rec.id, state="downloaded", path="raw/view", sha256=digest,
                   convert=True, convert_state="failed")
    src.write_bytes(other)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        url = base(project) + "/conversions/"
        manager = app.state.download_manager
        assert client.post(url + "D1/retry").status_code == 200
        client.portal.call(manager.idle)
        row = records.get(rec.id)
        assert row.convert_source_sha256 == hashlib.sha256(other).hexdigest()
        assert row.sha256 == digest
        src.write_bytes(original)
        called = []

        async def unexpected(*args, **kwargs):
            called.append(True)

        manager.converter = unexpected
        told = []
        manager.notices = SimpleNamespace(batch=lambda kind, _project, noun, rid, **_: told.append((kind, noun, rid)))
        revision = re.search(r'data-revision="([a-f0-9]{64})"', client.get(url + "list").text)[1]
        response = client.post(url + "D1/unlock", headers={"Content-Type": "application/octet-stream",
                               "X-Conversion-Revision": revision}, content=b"fixture only")
        assert response.status_code == 202
        client.portal.call(manager.idle)
        assert not called and "changed" in records.get(rec.id).convert_reason
        assert told == [("failed", "conversion", "D1")]
        assert records.get(rec.id).sha256 == digest


def test_unlock_unstarted_cleanup(tmp_path, monkeypatch):
    from app.convert_store import ConversionStore
    from app.download_manager import unlock_target
    from app import converter_env as ce
    app, project, _ = downloads_app(tmp_path)
    store = ProjectStore(project)
    records = ConversionStore(store.root)
    row = records.add("doc", request="", agent="", auto_run=0, round_n=None, manual=True)
    row = records.update(row.id, state="failed", reason="Password required", source_sha256="0"*64)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        manager = app.state.download_manager
        revision = unlock_target(project, row, store.coding_policy().downloads.folder, ce.current_state().selected).revision

        async def check():
            secret = bytearray(b"fixture")
            assert await manager.start_unlock(project, row.id, revision, secret) is None
            task = next(iter(manager._tasks))
            assert "fixture" not in repr(task)
            task.cancel()
            await manager.idle()
            assert not any(secret) and not manager.converting() and not manager.conversion_jobs(store.root)
            assert records.load()[0] == row

        client.portal.call(check)


def test_unlock_guards_after_identification_and_extraction(tmp_path, monkeypatch):
    import hashlib
    from app import converter_env as ce, doc_convert as dc
    from app.convert_store import ConversionStore
    from app.download_manager import unlock_target

    app, project, downloads = downloads_app(tmp_path)
    store = ProjectStore(project)
    records = ConversionStore(store.root)
    path = store.project_path / "doc"
    path.write_bytes(b"%PDF-1.7 original")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        manager = app.state.download_manager
        folder = store.coding_policy().downloads.folder
        selected = ce.current_state().selected

        async def race():
            for interrupt in ("identify", "pdf-text"):
                path.write_bytes(b"%PDF-1.7 original")
                row = records.add("doc", request="", agent="", auto_run=0, round_n=None, manual=True)
                row = records.update(row.id, state="failed", reason="Password required", source_sha256=digest)
                target = unlock_target(project, row, folder, selected)
                calls = []
                paused, resume = asyncio.Event(), asyncio.Event()

                async def step(run, staged, kind, limit, **kw):
                    calls.append(kind)
                    if kind == interrupt:
                        paused.set()
                        await resume.wait()
                    if kind == "identify":
                        return dc._Text('{"label":"pdf","password_required":true}')
                    return dc._Text("content" * 12, text_chars=84)

                monkeypatch.setattr(dc, "_step", step)
                secret = bytearray(b"fixture")
                assert await manager.start_unlock(project, row.id, target.revision, secret) is None
                await asyncio.wait_for(paused.wait(), 5)
                path.write_bytes(b"%PDF-1.7 different")
                resume.set()
                await manager.idle()
                assert calls[-1] == interrupt
                assert records.load()[-1].state == "failed" and not any(secret)
                assert not (store.project_path / target.destination).exists()

        client.portal.call(race)


def test_unlock_reservation_blocks_ordinary_retry(tmp_path):
    from app import converter_env as ce
    from app.download_manager import unlock_target
    from app.storage import StorageError
    import pytest
    app, project, downloads = downloads_app(tmp_path)
    store = ProjectStore(project)
    row = add(downloads, "https://example.org/doc")
    row = downloads.update(row.id, state="downloaded", path="raw/doc", convert_state="failed",
                           convert_reason="Password required", convert_source_sha256="f"*64)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        manager = app.state.download_manager
        target = unlock_target(project, row, store.coding_policy().downloads.folder, ce.current_state().selected)

        async def race():
            assert await manager.start_unlock(project, row.id, target.revision, bytearray(b"test")) is None
            with pytest.raises(StorageError):
                manager.retry_conversion(store.project_path, store.root, row.id, project.id)
            assert downloads.get(row.id) == row
            await manager.idle()

        client.portal.call(race)


def test_unlock_lifecycle_and_private_errors(tmp_path, monkeypatch, caplog):
    import hashlib
    import secrets
    import pytest
    from app import converter_env as ce, download_manager as dm
    from app.convert_store import ConversionStore
    from app.routes.conversions import read_secret
    from starlette.requests import ClientDisconnect, Request

    app, project, _ = downloads_app(tmp_path)
    store = ProjectStore(project)
    records = ConversionStore(store.root)
    path = store.project_path / "locked"
    path.write_bytes(b"%PDF-1.7")
    canary = secrets.token_hex(16)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        manager = app.state.download_manager

        async def run():
            async def disconnect():
                return {"type": "http.disconnect"}

            request = Request({"type":"http", "headers":[(b"content-length", b"1"),
                              (b"content-type", b"application/octet-stream")]}, disconnect)
            with pytest.raises(ClientDisconnect):
                await read_secret(request)
            for event in ("schedule", "exception", "cancel", "shutdown", "stage"):
                row = records.add(path.name, request="", agent="", auto_run=0, round_n=None, manual=True)
                row = records.update(row.id, state="failed", reason="Password required",
                                     source_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
                target = dm.unlock_target(project, row, store.coding_policy().downloads.folder, ce.current_state().selected)
                secret = bytearray(canary.encode())
                manager._closing = False
                started = asyncio.Event()

                async def held(*args, **kwargs):
                    started.set()
                    if event == "exception":
                        raise ValueError(canary)
                    await asyncio.Event().wait()

                def scheduling_error(coro):
                    coro.close()
                    raise RuntimeError("scheduling failed")

                with monkeypatch.context() as patch:
                    patch.setattr(manager, "converter", held)
                    if event == "schedule":
                        patch.setattr(manager, "_track", scheduling_error)
                        with pytest.raises(RuntimeError):
                            await manager.start_unlock(project, row.id, target.revision, secret)
                    else:
                        if event == "stage":
                            patch.setattr(dm, "_stage", held)
                        assert await manager.start_unlock(project, row.id, target.revision, secret) is None
                        await asyncio.wait_for(started.wait(), 3)
                        if event == "cancel":
                            await manager.cancel_conversion(store.root, row.id)
                        if event in ("shutdown", "stage"):
                            manager.close()
                            await manager.shutdown()
                        await manager.idle()
                assert not manager.converting() and not manager.conversion_jobs(store.root)
                assert not any(secret)
                assert records.load()[-1].state == ("cancelled" if event == "cancel" else "failed")

        client.portal.call(run)
        assert not (canary in caplog.text or canary in repr(records.load()))


def test_unlock_waits_for_worker_exit_before_releasing_slot(tmp_path, unlock_pack):
    from functools import partial
    import hashlib
    import os
    import psutil
    from app import converter_env as ce
    from app.convert_store import ConversionStore
    from app.doc_convert import convert_file
    from app.download_manager import unlock_target
    from tests.test_download_manager import until

    app, project, _ = downloads_app(tmp_path)
    store = ProjectStore(project)
    records = ConversionStore(store.root)
    source = store.project_path / "doc"
    source.write_bytes(b"%PDF-1.7 sample")
    worker = tmp_path / "stub" / "worker.py"
    worker.parent.mkdir()
    worker.write_text(
        "import os, sys, pathlib, time\n"
        "out = pathlib.Path(sys.argv[2])\n"
        "if sys.argv[3].startswith('identify'):\n"
        "    out.write_text('{\"label\":\"pdf\",\"password_required\":true}')\n"
        "else:\n"
        "    assert sys.argv[3]=='pdf-text' and len(sys.stdin.buffer.read())==32\n"
        "    out.with_name('pid.tmp').write_text(str(os.getpid()))\n"
        "    out.with_name('pid.tmp').rename(out.with_name('pid'))\n"
        "    time.sleep(60)\n")
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        manager = app.state.download_manager
        manager.converter = partial(convert_file, worker=worker)
        scratch = store.root / "downloads/.converting"
        told = []
        manager.notices = SimpleNamespace(batch=lambda kind, _project, noun, rid, **_: told.append((kind, noun, rid)))

        async def check():
            for cancel in (True, False):
                row = records.add("doc", request="", agent="", auto_run=0, round_n=None, manual=True)
                row = records.update(row.id, state="failed", reason="Password required",
                                     source_sha256=hashlib.sha256(source.read_bytes()).hexdigest())
                target = unlock_target(project, row, store.coding_policy().downloads.folder, ce.current_state().selected)
                secret = bytearray(os.urandom(32))
                assert await manager.start_unlock(project, row.id, target.revision, secret) is None
                await until(lambda: any(scratch.glob("convert-*/pid")))
                pid = int(next(scratch.glob("convert-*/pid")).read_text())
                # A sandbox's PID namespace may hide the host PID. Track the owned process tree.
                workers = psutil.Process().children(recursive=True)
                owned = []
                for proc in workers:
                    try:
                        if proc.pid == pid or any("worker.py" in arg for arg in proc.cmdline()):
                            owned.append(proc)
                    except psutil.NoSuchProcess:
                        pass
                assert owned and not any(secret)
                if cancel:
                    await manager.cancel_conversion(store.root, row.id)
                else:
                    await manager.shutdown()
                async with manager.conversion_slot():
                    assert all(not p.is_running() for p in owned)
                    assert not list(scratch.iterdir())
                    assert records.load()[-1].state == ("cancelled" if cancel else "failed")
            assert told == []  # neither a Cancel nor a shutdown is a failure

        client.portal.call(check)


def test_unlock_survives_http_disconnect_until_uvicorn_shutdown(tmp_path, unlock_pack):
    import hashlib
    import httpx
    import os
    import psutil
    import re
    import threading
    import time
    import uvicorn
    from functools import partial
    from app.convert_store import ConversionStore
    from app.doc_convert import convert_file

    app, project, _ = downloads_app(tmp_path)
    store = ProjectStore(project)
    source = store.project_path / "doc"
    source.write_bytes(b"%PDF-1.7 sample")
    records = ConversionStore(store.root)
    row = records.add("doc", request="", agent="", auto_run=0, round_n=None, manual=True)
    records.update(row.id, state="failed", reason="Password required",
                   source_sha256=hashlib.sha256(source.read_bytes()).hexdigest())
    worker = tmp_path / "stub" / "worker.py"
    worker.parent.mkdir()
    worker.write_text(
        "import pathlib, sys, time\n"
        "out = pathlib.Path(sys.argv[2])\n"
        "if sys.argv[3].startswith('identify'):\n"
        "    out.write_text('{\"label\":\"pdf\",\"password_required\":true}')\n"
        "else:\n"
        "    assert len(sys.stdin.buffer.read()) == 32\n"
        "    out.with_name('accepted').touch()\n"
        "    time.sleep(60)\n")
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_config=None))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    scratch = store.root / "downloads/.converting"
    pids = []
    try:
        deadline = time.monotonic() + 15
        while not server.started:
            assert time.monotonic() < deadline
            time.sleep(.05)
        port = server.servers[0].sockets[0].getsockname()[1]
        manager = app.state.download_manager
        manager.converter = partial(convert_file, worker=worker, on_step=lambda pid: pids.append(pid))
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False) as client:
            url = base(project) + "/conversions/"
            revision = re.search(r'data-revision="([a-f0-9]{64})"', client.get(url + "list").text)[1]
            response = client.post(url + "C1/unlock", content=os.urandom(16).hex().encode(),
                                   headers={"Content-Type": "application/octet-stream",
                                            "X-Conversion-Revision": revision})
            assert response.status_code == 202
        while not any(scratch.glob("convert-*/accepted")):
            assert time.monotonic() < deadline
            time.sleep(.05)
        process = psutil.Process(pids[-1])
        owned = [process, *process.children(recursive=True)]
        assert manager.converting()
    finally:
        server.should_exit = True
        thread.join(15)
    assert not thread.is_alive() and all(not proc.is_running() for proc in owned)
    assert records.load()[0].state == "failed" and not manager.converting()
    assert not list(scratch.iterdir())
