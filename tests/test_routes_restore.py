"""Preview and restore from the Reset tab (AR)."""

from __future__ import annotations

import asyncio
import html
import json
import re
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

import httpx
import pytest
from fastapi.testclient import TestClient

from app import restore, restore_gate
from app.notes import NoteStore
from app.routes import events
from app.routes import restore as routes_restore
from app.storage import ProjectStore, RegistryStore
from tests.test_remove_build_runs import write_legacy_run
from tests.test_routes_projects import _reset_project, project_app

LOCAL, LAN = ("127.0.0.1", 50000), ("192.168.1.20", 50000)


def cleared(tmp_path: Path, scope: str = "history"):
    app, settings = project_app(tmp_path)
    project, store, questions = _reset_project(tmp_path, settings)
    prefix = f"/projects/{quote(project.name, safe='')}"
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        client.post(f"{prefix}/reset", data={"scope": scope})
    (archive,) = (store.root / "archive").glob("*.zip")
    return app, project, store, questions, prefix, archive.name


def form(page: str) -> dict[str, str]:
    return {name: html.unescape(value) for name, value in re.findall(r'name="(name|level|token)" value="([^"]*)"', page)}


@pytest.mark.parametrize("scope", ["history", "agents", "full"])
def test_preview_then_restore_reports_the_backup(tmp_path: Path, scope: str) -> None:
    app, project, store, questions, prefix, name = cleared(tmp_path, scope)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        listed = client.get(f"{prefix}/settings/reset")
        shown = client.get(f"{prefix}/reset/archives/{name}")
        data = form(shown.text) | ({} if scope == "full" else {"accept_unknown": "true"})
        done = client.post(f"{prefix}/reset/restore", data=data)
    assert name in listed.text
    assert shown.status_code == 200 and data["level"] == scope
    (backup,) = (store.root / "archive").glob("*before-restore*.zip")
    assert done.status_code == 200 and f"<code>{backup.name}</code>" in done.text
    assert [q.question for q in questions.load().questions] == ["Old?"]
    assert [n.text for n in NoteStore(store.root).load().notes] == ["Old note"]
    assert len(ProjectStore(project).list_sessions()) == 2


def test_an_archive_without_an_owner_needs_its_own_confirmation(tmp_path: Path) -> None:
    app, _project, store, questions, prefix, name = cleared(tmp_path)
    path = store.root / "archive" / name
    import zipfile
    with zipfile.ZipFile(path, "a") as archive:
        archive.comment = b""
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        shown = client.get(f"{prefix}/reset/archives/{name}")
        refused = client.post(f"{prefix}/reset/restore", data=form(shown.text))
        done = client.post(f"{prefix}/reset/restore", data=form(shown.text) | {"accept_unknown": "true"})
    assert 'name="accept_unknown"' in shown.text
    assert refused.status_code == 409 and "data-page-alert>Nothing was restored: This archive does not say" in refused.text
    assert done.status_code == 200 and len(questions.load().questions) == 1


def test_another_machine_can_neither_preview_nor_restore(tmp_path: Path) -> None:
    app, _project, _store, questions, prefix, name = cleared(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LAN) as lan:
        shown = lan.get(f"{prefix}/reset/archives/{name}")
        done = lan.post(f"{prefix}/reset/restore", data={"name": name, "level": "history", "token": "x"})
    assert (shown.status_code, done.status_code) == (403, 403)
    assert questions.load().questions == []


def test_a_busy_agent_or_a_changed_project_refuses(tmp_path: Path) -> None:
    app, _project, store, questions, prefix, name = cleared(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        data = form(client.get(f"{prefix}/reset/archives/{name}").text)
        NoteStore(store.root).add("Written since the preview", auto_run=2)
        changed = client.post(f"{prefix}/reset/restore", data=data)
        data = form(client.get(f"{prefix}/reset/archives/{name}").text)
        config = store.load_session("1" * 32)
        config.status = "running"
        store.save_session(config)
        busy = client.post(f"{prefix}/reset/restore", data=data)
    assert changed.status_code == 409 and "preview it again" in changed.text
    assert busy.status_code == 409 and "running agent" in busy.text
    assert questions.load().questions == []
    assert not list((store.root / "archive").glob("*before-restore*"))


def test_an_unknown_archive_is_not_found(tmp_path: Path) -> None:
    app, _project, _store, _questions, prefix, _name = cleared(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        for name in ("missing.zip", "20261112T144731Z-history-7e34fda0.zip"):
            assert client.get(f"{prefix}/reset/archives/{name}").status_code == 404


@pytest.mark.asyncio
async def test_a_closed_browser_does_not_stop_a_restore(tmp_path: Path, monkeypatch) -> None:
    app, _project, _store, questions, prefix, name = cleared(tmp_path)
    started, release = threading.Event(), threading.Event()
    prepare = restore.prepare

    def slow(*args, **kwargs):
        started.set()
        assert release.wait(5)
        return prepare(*args, **kwargs)

    monkeypatch.setattr(restore, "prepare", slow)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, client=LOCAL)
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            data = form((await client.get(f"{prefix}/reset/archives/{name}")).text)
            request = asyncio.create_task(client.post(f"{prefix}/reset/restore", data=data))
            assert await asyncio.to_thread(started.wait, 5)
            request.cancel()
            await asyncio.gather(request, return_exceptions=True)
            release.set()
            await asyncio.gather(*app.state.restore_tasks)
    assert len(questions.load().questions) == 1


def test_start_up_settles_an_interrupted_restore_before_opening_the_project(tmp_path: Path, monkeypatch) -> None:
    app, _project, store, questions, prefix, name = cleared(tmp_path)
    questions_before = questions.load().to_dict()
    shown = restore.preview(store, name)
    prepared = restore.prepare(store, name, shown.level, shown.token)

    class Killed(BaseException):
        pass

    rename, calls = restore.os.rename, []

    def dies(source, target):
        if len(calls) == 3:
            raise Killed
        calls.append(source)
        rename(source, target)

    monkeypatch.setattr(restore.os, "rename", dies)
    with pytest.raises(Killed):
        restore.swap(prepared)
    monkeypatch.undo()
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        assert client.get(f"{prefix}/settings/reset").status_code == 200
    assert questions.load().to_dict() == questions_before
    assert not (store.root / ".restore").exists()


@pytest.mark.asyncio
async def test_a_page_being_read_finishes_before_the_swap_and_new_ones_wait(tmp_path: Path, monkeypatch) -> None:
    app, project, store, questions, prefix, name = cleared(tmp_path)
    settings = app.state.settings
    other_folder = tmp_path / "other"
    other_folder.mkdir()
    RegistryStore(settings.home).register("Other", other_folder)
    reading, read_on, swapping, swap_on = (threading.Event() for _ in range(4))
    listed, swap, order = restore.preview, restore.swap, []

    def slow_preview(*args, **kwargs):
        reading.set()
        assert read_on.wait(5)
        result = listed(*args, **kwargs)
        order.append("read")
        return result

    def slow_swap(prepared):
        order.append("swap")
        swapping.set()
        assert swap_on.wait(5)
        swap(prepared)

    page = {"accept": "text/html"}
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, client=LOCAL)
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            data = form((await client.get(f"{prefix}/reset/archives/{name}")).text)
            monkeypatch.setattr(restore, "preview", slow_preview)
            monkeypatch.setattr(restore, "swap", slow_swap)
            reader = asyncio.create_task(client.get(f"{prefix}/reset/archives/{name}"))
            assert await asyncio.to_thread(reading.wait, 5)
            restoring = asyncio.create_task(client.post(f"{prefix}/reset/restore", data=data))
            while app.state.restore_gate.reason(project.id) is None:
                await asyncio.sleep(0)
            refused = await client.get(f"{prefix}/chat", headers=page)
            posted = await client.post(f"{prefix}/sessions", data={"name": "Gamma"})
            by_id = await client.get(f"/projects/{project.id}/chat", headers={"hx-request": "true"})
            again = await client.post(f"{prefix}/reset/restore", data=data, headers=page)
            assert order == []  # still waiting for the page that was open first
            read_on.set()
            assert await asyncio.to_thread(swapping.wait, 5)
            during = await client.get(f"{prefix}/chat", headers=page)
            home = await client.get("/")
            other = await client.get("/projects/Other/settings/reset")
            swap_on.set()
            done, first = await restoring, await reader
            after = await client.get(f"{prefix}/settings/reset")
            after_home = await client.get("/")
    assert [r.status_code for r in (refused, posted, by_id, again, during)] == [503] * 5
    assert "Restore in progress" in refused.text and "Restore in progress" in posted.json()["detail"]
    assert "Restore in progress" in by_id.json()["detail"]
    assert (home.status_code, other.status_code, first.status_code, after.status_code) == (200, 200, 200, 200)
    # Its card says so, and offers nothing the closed project would refuse.
    assert "Restore in progress" in home.text and "Registered path unavailable" not in home.text
    assert "/projects/Other/rebind" in home.text and f"{prefix}/rebind" not in home.text and f"{prefix}/rebind" in after_home.text
    assert done.status_code == 303 and order == ["read", "swap"]
    assert len(questions.load().questions) == 1


@pytest.mark.asyncio
async def test_a_page_that_never_finishes_refuses_the_restore(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(restore_gate, "DRAIN_SECONDS", 0.05)
    app, project, _store, questions, prefix, name = cleared(tmp_path)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, client=LOCAL)
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            data = form((await client.get(f"{prefix}/reset/archives/{name}")).text)
            with app.state.restore_gate.request(project.id):
                done = await client.post(f"{prefix}/reset/restore", data=data)
            assert app.state.restore_gate.reason(project.id) is None
    assert done.status_code == 409 and "still running; try again" in done.text
    assert questions.load().questions == []


def test_a_rollback_that_fails_keeps_only_this_project_closed_until_a_restart(tmp_path: Path, monkeypatch) -> None:
    app, _project, store, questions, prefix, name = cleared(tmp_path)
    before, rename = questions.load().to_dict(), restore.os.rename

    def fails(source, target):
        if Path(source).name == "sessions":
            raise OSError("disk error")
        rename(source, target)

    def breaks(*_args):
        raise OSError("still broken")

    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        data = form(client.get(f"{prefix}/reset/archives/{name}").text)
        with monkeypatch.context() as patch:
            patch.setattr(restore.os, "rename", fails)
            patch.setattr(restore, "_undo_steps", breaks)
            done = client.post(f"{prefix}/reset/restore", data=data, headers={"accept": "text/html"})
        refused = client.get(f"{prefix}/chat", headers={"accept": "text/html"})
        home = client.get("/")
    for page in (done, refused):
        assert page.status_code == 503 and "needs recovery" in page.text and "refresh" not in page.text
    assert home.status_code == 200
    with monkeypatch.context() as patch:
        patch.setattr(restore, "_undo_steps", breaks)
        with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
            blocked = client.get(f"{prefix}/chat", headers={"accept": "text/html"})
    assert blocked.status_code == 503 and "needs recovery" in blocked.text
    restarted, _settings = project_app(tmp_path)
    with TestClient(restarted, base_url="http://localhost", client=LOCAL) as client:
        assert client.get(f"{prefix}/settings/reset").status_code == 200
    assert questions.load().to_dict() == before and not (store.root / ".restore").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("closed", [False, True])
async def test_an_open_pages_reads_finish_before_the_swap(tmp_path: Path, monkeypatch, closed: bool) -> None:
    """The page's stream stays open, but a read it started holds the restore back, also when the
    page is closed meanwhile: its thread goes on reading."""

    app, project, _store, questions, prefix, name = cleared(tmp_path)
    reading, read_on, order = threading.Event(), threading.Event(), []
    access_state, swap = events.access_state, restore.swap

    def slow(store):
        reading.set()
        assert read_on.wait(5)
        result = access_state(store)
        order.append("read")
        return result

    monkeypatch.setattr(restore, "swap", lambda prepared: (order.append("swap"), swap(prepared)))
    async with app.router.lifespan_context(app):
        gate = app.state.restore_gate
        transport = httpx.ASGITransport(app=app, client=LOCAL)
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            data = form((await client.get(f"{prefix}/reset/archives/{name}")).text)
            monkeypatch.setattr(events, "access_state", slow)
            stream = events.page_events(SimpleNamespace(app=app, scope={"client": LOCAL, "headers": [(b"host", b"localhost")]}), project)
            assert (await anext(stream))["event"] == "ready"
            assert (await anext(stream))["event"] == "restored"  # the mark, before anything is read
            first = asyncio.create_task(anext(stream))
            assert await asyncio.to_thread(reading.wait, 5)
            if closed:
                first.cancel()
                await asyncio.gather(first, return_exceptions=True)
            with monkeypatch.context() as patch:
                patch.setattr(restore_gate, "DRAIN_SECONDS", 0.05)
                refused = await client.post(f"{prefix}/reset/restore", data=data)
            assert refused.status_code == 409 and "still running" in refused.text and gate.reason(project.id) is None
            restoring = asyncio.create_task(client.post(f"{prefix}/reset/restore", data=data))
            while gate.reason(project.id) is None:
                await asyncio.sleep(0)
            assert order == []
            read_on.set()
            assert (await restoring).status_code == 303
            if not closed:
                await first
                seen = []
                async with asyncio.timeout(5):
                    async for event in stream:  # still open; it announces the restore
                        seen.append(event["event"])
                        if event["event"] == "restored":
                            assert event["data"] == gate.mark(project.id)
                            break
                assert "downloads" not in seen[seen.index("restored"):]
            await stream.aclose()
    assert order[:2] == ["read", "swap"] and len(questions.load().questions) == 1


@pytest.mark.asyncio
async def test_a_preview_counts_until_its_thread_has_ended(tmp_path: Path, monkeypatch) -> None:
    """Also when its page is closed meanwhile (AR-5)."""

    app, project, _store, _questions, prefix, name = cleared(tmp_path)
    reading, read_on, order = threading.Event(), threading.Event(), []
    preview, swap = restore.preview, restore.swap

    async with app.router.lifespan_context(app):
        gate = app.state.restore_gate
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=LOCAL), base_url="http://localhost") as client:
            data = form((await client.get(f"{prefix}/reset/archives/{name}")).text)

            def slow(*args, **more):
                reading.set()
                assert read_on.wait(5)
                result = preview(*args, **more)
                order.append("read")
                return result

            monkeypatch.setattr(restore, "preview", slow)
            monkeypatch.setattr(restore, "swap", lambda prepared: (order.append("swap"), swap(prepared)))
            page = asyncio.create_task(client.get(f"{prefix}/reset/archives/{name}"))
            assert await asyncio.to_thread(reading.wait, 5)
            page.cancel()
            await asyncio.gather(page, return_exceptions=True)
            with monkeypatch.context() as patch:
                patch.setattr(restore_gate, "DRAIN_SECONDS", 0.05)
                refused = await client.post(f"{prefix}/reset/restore", data=data)
            assert refused.status_code == 409 and "still running" in refused.text and order == []
            restoring = asyncio.create_task(client.post(f"{prefix}/reset/restore", data=data))
            while gate.reason(project.id) is None:
                await asyncio.sleep(0)
            read_on.set()
            assert (await restoring).status_code == 303
    assert order == ["read", "swap"]


def test_a_note_for_another_run_than_the_one_shown_is_refused(tmp_path: Path) -> None:
    app, project, store, _questions, prefix, _name = cleared(tmp_path)
    shown, now = write_legacy_run(store, 1, "discussion"), write_legacy_run(store, 2, "discussion")
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        assert f'name="auto_id" value="{now}"' in client.get(f"{prefix}/chat").text
        stale = client.post(f"{prefix}/auto-notes", data={"text": "For run 1", "auto_id": shown})
        assert stale.status_code == 409 and stale.headers["HX-Trigger"] == "page-outdated"
        assert NoteStore(store.root).load().notes == []
        assert client.post(f"{prefix}/auto-notes", data={"text": "For run 2", "auto_id": now}).status_code == 200
    assert [(note.text, note.auto_run) for note in NoteStore(store.root).load().notes] == [("For run 2", 2)]


@pytest.mark.asyncio
async def test_a_run_stream_counts_until_its_first_event(tmp_path: Path) -> None:
    gate, sent = restore_gate.RestoreGate(), []

    async def send(message) -> None:
        sent.append((message["type"], gate._requests["p"]))

    sending = restore_gate.until_first_part(send, gate.hold("p"))
    for kind in ("http.response.start", "http.response.body", "http.response.body"):
        await sending({"type": kind})
    assert sent == [("http.response.start", 1), ("http.response.body", 1), ("http.response.body", 0)]


def test_a_restore_is_refused_at_once_while_an_agent_works(tmp_path: Path, monkeypatch) -> None:
    app, project, _store, _questions, prefix, name = cleared(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        data = form(client.get(f"{prefix}/reset/archives/{name}").text)
        monkeypatch.setattr(app.state.manager, "has_active_project", lambda _id: True)
        monkeypatch.setattr(app.state.restore_gate, "close", None)  # would fail if it were called
        refused = client.post(f"{prefix}/reset/restore", data=data)
    assert refused.status_code == 409 and "active agent work" in refused.text


def test_every_answer_names_the_data_it_was_made_from(tmp_path: Path) -> None:
    app, _project, _store, _questions, prefix, name = cleared(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        shown = client.get(f"{prefix}/reset/archives/{name}")
        done = client.post(f"{prefix}/reset/restore", data=form(shown.text) | {"accept_unknown": "true"},
                           follow_redirects=False)
        after = client.get(f"{prefix}/questions")
        chat = client.get(f"{prefix}/chat")
    run, _, count = shown.headers["x-delibra-restore"].partition(".")
    assert (count, done.status_code, after.headers["x-delibra-restore"]) == ("0", 303, f"{run}.1")
    assert f'data-restore="{run}.1"' in chat.text


def test_global_settings_leave_a_closed_project_alone(tmp_path: Path) -> None:
    app, project, store, _questions, prefix, _name = cleared(tmp_path)
    store.set_prompt_override("downloads", "mine {status_path} {request_file} {wait}")
    compare = {"template": "x", "project": project.id}
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        assert project.name in client.get("/settings/prompts").text
        client.portal.call(app.state.restore_gate.close, project.id)
        moved = store.root / "moved"
        store.sessions_root.rename(moved)  # as between two renames of the swap
        answers = [client.get("/settings/prompts"), client.get("/settings/instruction"), client.get("/"),
                   client.post("/settings/prompts/downloads", data={"action": "reset", "replace": project.id}),
                   client.post("/settings/prompts/downloads/compare", data=compare)]
        assert not store.sessions_root.exists()
        moved.rename(store.sessions_root)
        app.state.restore_gate.open(project.id)
        assert client.post("/settings/prompts/downloads/compare", data=compare).status_code == 200
    assert [answer.status_code for answer in answers] == [200, 200, 200, 200, 503]
    assert "not replaced in" in answers[3].text and "Restore in progress" in answers[3].text
    assert ProjectStore(project).prompt_overrides()


@pytest.mark.asyncio
@pytest.mark.parametrize("tab", ["prompts", "instruction"])
async def test_a_global_settings_read_finishes_before_the_swap(tmp_path: Path, monkeypatch, tab: str) -> None:
    from app.routes import settings as routes

    app, project, _store, questions, prefix, name = cleared(tmp_path)
    reading, read_on, order, swap = threading.Event(), threading.Event(), [], restore.swap

    class Slow(ProjectStore):
        def __init__(self, opened) -> None:
            reading.set()
            assert read_on.wait(5)
            super().__init__(opened)
            order.append("read")

    monkeypatch.setattr(routes, "ProjectStore", Slow)
    monkeypatch.setattr(restore, "swap", lambda prepared: (order.append("swap"), swap(prepared)))
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, client=LOCAL)
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            data = form((await client.get(f"{prefix}/reset/archives/{name}")).text)
            page = asyncio.create_task(client.get(f"/settings/{tab}"))
            assert await asyncio.to_thread(reading.wait, 5)
            page.cancel()  # the page is closed; its thread goes on reading
            await asyncio.gather(page, return_exceptions=True)
            with monkeypatch.context() as patch:
                patch.setattr(restore_gate, "DRAIN_SECONDS", 0.05)
                refused = await client.post(f"{prefix}/reset/restore", data=data)
            assert refused.status_code == 409 and "still running" in refused.text and order == []
            read_on.set()
            assert (await client.post(f"{prefix}/reset/restore", data=data)).status_code == 303
    assert order == ["read", "swap"] and len(questions.load().questions) == 1


@pytest.mark.asyncio
async def test_a_second_restore_let_in_earlier_does_not_open_the_closed_project(tmp_path: Path, monkeypatch) -> None:
    """Both requests passed the open gate; the later one must not draw the Settings page."""

    app, project, store, questions, prefix, name = cleared(tmp_path)
    swapping, swap_on, swap = threading.Event(), threading.Event(), restore.swap
    second_in, let_second = asyncio.Event(), asyncio.Event()

    def slow_swap(prepared):
        moved = store.root / "moved"
        store.sessions_root.rename(moved)
        swapping.set()
        assert swap_on.wait(5)
        assert not store.sessions_root.exists()  # nobody opened the project meanwhile
        moved.rename(store.sessions_root)
        swap(prepared)

    monkeypatch.setattr(restore, "swap", slow_swap)
    really_restore = routes_restore._restore
    calls: list[str] = []

    async def second_waits(*args):
        calls.append("in")
        if len(calls) == 1:  # admitted first, but the other request closes the project before it
            second_in.set()
            await let_second.wait()
        return await really_restore(*args)

    monkeypatch.setattr(routes_restore, "_restore", second_waits)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, client=LOCAL)
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            data = form((await client.get(f"{prefix}/reset/archives/{name}")).text)
            late = asyncio.create_task(client.post(f"{prefix}/reset/restore", data=data))
            await second_in.wait()
            restoring = asyncio.create_task(client.post(f"{prefix}/reset/restore", data=data))
            try:
                assert await asyncio.to_thread(swapping.wait, 5)
                let_second.set()
                refused = await late
            finally:
                let_second.set()
                swap_on.set()
            done = await restoring
    assert (refused.status_code, done.status_code) == (503, 303)
    assert "Restore in progress" in refused.json()["detail"] and len(questions.load().questions) == 1


def test_a_finished_restore_that_does_not_fit_closes_the_project(tmp_path: Path, monkeypatch) -> None:
    app, _project, store, _questions, prefix, name = cleared(tmp_path)
    swap = restore.swap

    def then_loses_a_copy(prepared) -> None:
        swap(prepared)
        (store.root / ".restore/old/sessions").rename(tmp_path / "elsewhere")

    monkeypatch.setattr(restore, "swap", then_loses_a_copy)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        data = form(client.get(f"{prefix}/reset/archives/{name}").text)
        done = client.post(f"{prefix}/reset/restore", data=data)
        refused = client.get(f"{prefix}/chat")
    assert (done.status_code, refused.status_code) == (503, 503)
    assert (store.root / ".restore/old").is_dir()


def interrupted(tmp_path: Path, monkeypatch):
    """A project whose restore was killed while its agents were out of place."""

    app, project, store, _questions, prefix, name = cleared(tmp_path)
    shown = restore.preview(store, name)
    prepared = restore.prepare(store, name, shown.level, shown.token, accept_unknown=True)
    really = restore._place

    class Killed(BaseException):
        pass

    def place(source: Path, target: Path) -> None:
        if target.name == "sessions":
            raise Killed
        really(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(restore, "_place", place)
        with pytest.raises(Killed):
            restore.swap(prepared)
    assert not (store.root / "sessions").exists()
    return app, project, prefix


@pytest.mark.parametrize("way", ["rebind", "register", "the drive comes back"])
def test_an_interrupted_restore_is_settled_wherever_its_folder_is_opened(tmp_path: Path, monkeypatch, way: str) -> None:
    app, project, prefix = interrupted(tmp_path, monkeypatch)
    folder, away = Path(project.path), tmp_path / "moved"
    folder.rename(away)
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        if way == "the drive comes back":
            away.rename(folder)
            answer = client.get(f"{prefix}/chat")
        elif way == "rebind":
            answer = client.post(f"{prefix}/rebind", data={"path": str(away)})
        else:
            client.post(f"{prefix}/unregister")
            answer = client.post("/projects", data={"name": "Again", "path": str(away)})
        assert answer.status_code == 200
        (now,) = app.state.registry.list_projects()
    assert len(ProjectStore(now).list_sessions()) == 2 and not (Path(now.path) / ".delibra/.restore").exists()


@pytest.mark.parametrize("way", ["rebind", "register"])
def test_a_folder_whose_restore_cannot_be_settled_is_not_opened(tmp_path: Path, monkeypatch, way: str) -> None:
    app, project, prefix = interrupted(tmp_path, monkeypatch)
    folder, away = Path(project.path), tmp_path / "moved"
    folder.rename(away)
    (away / ".delibra/.restore/journal.json").write_text("{")
    with TestClient(app, base_url="http://localhost", client=LOCAL) as client:
        if way == "rebind":
            answer = client.post(f"{prefix}/rebind", data={"path": str(away)})
        else:
            client.post(f"{prefix}/unregister")
            answer = client.post("/projects", data={"name": "Again", "path": str(away)})
        listed = [item.path for item in app.state.registry.list_projects()]
    assert answer.status_code == 422 and "interrupted restore cannot be read" in answer.json()["detail"]
    assert listed == ([str(folder)] if way == "rebind" else [])
    assert not (away / ".delibra/sessions").exists()


def test_a_planted_restore_brings_no_access_back_after_registration(tmp_path: Path) -> None:
    """Another machine registers the folder, so its access is turned off, also what waits in .restore/."""

    app, settings = project_app(tmp_path)
    folder = tmp_path / "adopted"
    folder.mkdir()
    store = ProjectStore(RegistryStore(tmp_path / "elsewhere").register("Adopted", folder))
    policy = store.coding_policy()
    policy.enabled = True
    store.replace_coding_policy(policy)
    base, here = store.root / ".restore", ("manifest.json", "manifest.json.bak")
    (base / "old").mkdir(parents=True)
    (base / "new/.delibra").mkdir(parents=True)
    text = store.manifest_path.read_text()
    for name in here:
        (base / "old" / name).write_text(text)
    (base / "journal.json").write_text(json.dumps({"version": 1, "level": "full", "committed": False, "moves": [
        {"path": path, "had": path in here, "new": path in here} for path in restore._paths("full")]}))
    with TestClient(app, base_url="http://localhost", client=LAN) as client:
        assert client.post("/projects", data={"name": "Adopted", "path": str(folder)}, follow_redirects=False).status_code == 303
    again, _settings = project_app(tmp_path)
    with TestClient(again, base_url="http://localhost", client=LAN):
        (project,) = again.state.registry.list_projects()
        assert not ProjectStore(project).coding_policy().enabled


@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["refused", "never drained"])
async def test_a_page_hears_what_it_missed_when_a_restore_is_refused(tmp_path: Path, monkeypatch, end: str) -> None:
    app, project, _store, _questions, prefix, name = cleared(tmp_path)
    got: list[str] = []
    async with app.router.lifespan_context(app):
        gate = app.state.restore_gate

        async def page() -> None:
            async for event in events.page_events(SimpleNamespace(app=app, scope={"client": LOCAL, "headers": [(b"host", b"localhost")]}), project):
                got.append(event["event"])

        reader = asyncio.create_task(page())
        await asyncio.sleep(0.3)
        got.clear()

        def meanwhile() -> None:
            for kind in ("transfers", "notes"):
                app.state.events.publish(kind, project.id)

        release = None
        if end == "refused":
            loop, really = asyncio.get_running_loop(), restore.prepare

            def slow(*args, **kwargs):
                loop.call_soon_threadsafe(meanwhile)
                time.sleep(0.3)
                return really(*args, **kwargs)

            monkeypatch.setattr(restore, "prepare", slow)
        else:
            monkeypatch.setattr(restore_gate, "DRAIN_SECONDS", 0.3)
            release = gate.hold(project.id)
            asyncio.get_running_loop().call_later(0.1, meanwhile)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=LOCAL), base_url="http://localhost") as client:
            answer = await client.post(f"{prefix}/reset/restore", data={"name": name, "level": "history", "token": "old"})
        await asyncio.sleep(0.3)
        if release is not None:
            release()
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)
    assert answer.status_code == 409
    assert {"downloads", "conversions", "notes"} <= set(got)
