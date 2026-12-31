from __future__ import annotations

import asyncio
import json
from pathlib import Path
import threading

from fastapi.testclient import TestClient

from app.model_servers import Listed, read_servers
from app.pi_check import Step
from app.pi_server_test import STEPS, TestRecord as Record, fingerprint, read_records, save_record, system_version
from app import model_servers
from app.routes import model_servers as routes
from tests.test_routes_global_settings import LAN, LOCAL, make_app

URL = "/settings/model-servers"
FORM = {"id": "", "name": "Home", "url": "http://192.168.1.10:8080/v1", "private_http": "on", "model": "qwen", "context": "65,536",
        "output": "", "reserve": "", "thinking": "qwen-chat-template", "parallel": "1", "quota": "unmetered", "on_change": "ask",
        "retries": "1", "timeout": "", "enabled": "on", "action": "save"}


def local(app) -> TestClient:
    return TestClient(app, base_url="http://localhost", client=LOCAL)


def saved(tmp_path: Path) -> dict:
    return json.loads((tmp_path / "home" / "config.json").read_text()).get("model_servers", {})


def test_a_server_is_added_changed_and_removed(tmp_path: Path) -> None:
    with local(make_app(tmp_path)) as client:
        assert client.post(URL, data=FORM, follow_redirects=False).status_code == 303
        (server_id, entry), = saved(tmp_path).items()
        assert (entry["context"], entry["output"], entry["private_http"]) == (65_536, 0, True)
        page = client.get("/settings/agents").text
        assert "http://192.168.1.10:8080/v1" in page and "Not tested with these settings" in page
        client.post(URL, data={**FORM, "id": server_id, "name": "Attic", "parallel": "3"})
        assert {key: item["name"] for key, item in saved(tmp_path).items()} == {server_id: "Attic"}
        client.post(f"{URL}/{server_id}/remove")
        assert saved(tmp_path) == {}
        assert client.post(URL, data={**FORM, "id": server_id}).status_code == 422  # never brought back


def test_a_refused_save_keeps_what_was_typed(tmp_path: Path) -> None:
    with local(make_app(tmp_path, max_run_timeout=3_600)) as client:
        for change, message in (({"url": "http://8.8.8.8/v1"}, "Plain HTTP is allowed only"), ({"context": "abc"}, "whole number"),
                                ({"context": "4096"}, "Context size must be"), ({"timeout": "3601"}, "at most 3,600"), ({"name": "<b>"}, None)):
            answer = client.post(URL, data={**FORM, **change})
            if message is None:
                assert "<b>" not in answer.text
                continue
            assert answer.status_code == 422 and message in answer.text and f'value="{next(iter(change.values()))}"' in answer.text


def test_a_server_that_is_off_is_checked_too_but_may_be_away(tmp_path: Path, monkeypatch) -> None:
    off = {key: value for key, value in FORM.items() if key != "enabled"}
    answers = {"public.example": ["8.8.8.8"], "away.local": []}
    real = model_servers.destination
    monkeypatch.setattr(model_servers, "destination", lambda url, private_http, resolve=lambda host, _port: answers[host]:
                        real(url, private_http, resolve))
    with local(make_app(tmp_path)) as client:
        for url in ("http://192.0.2.5/v1", "http://public.example/v1"):
            assert client.post(URL, data={**off, "url": url}).status_code == 422
        assert client.post(URL, data={**FORM, "url": "http://away.local/v1"}).status_code == 422
        assert client.post(URL, data={**off, "url": "http://away.local/v1"}, follow_redirects=False).status_code == 303


def test_a_lower_ceiling_of_delibra_is_shown(tmp_path: Path) -> None:
    with local(make_app(tmp_path)) as client:
        client.post(URL, data={**FORM, "timeout": "7200"})
    with local(make_app(tmp_path, max_run_timeout=3_600)) as client:
        assert "turn time limit 3,600 s" in client.get("/settings/agents").text


def test_only_this_machine_may_use_it(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost", client=LAN) as client:
        answers = [client.post(URL, data=FORM), client.post(f"{URL}/x/remove"), client.post(f"{URL}/x/test"), client.get(f"{URL}/x/test")]
    assert [answer.status_code for answer in answers] == [403] * 4
    assert not (tmp_path / "home" / "config.json").exists()


def test_reading_from_the_server_fills_the_form_and_saves_nothing(tmp_path: Path, monkeypatch) -> None:
    async def found(_url: str, _private_http: bool) -> tuple[Listed, ...]:
        return Listed("big", 131_072), Listed("small", 16_384), Listed("silent", None)

    monkeypatch.setattr(routes, "discover", found)
    with local(make_app(tmp_path)) as client:
        for typed, model, size in (("", "big", 131_072), ("small", "small", 16_384), ("silent", "silent", "65,536")):
            page = client.post(URL, data={**FORM, "action": "read", "model": typed, "name": ""}).text
            assert f'value="{model}"' in page and f'value="{size}"' in page and "Not saved yet. Models: big, small, silent" in page

        async def silent(_url: str, _private_http: bool) -> tuple[Listed, ...]:
            return (Listed("new", None),)

        monkeypatch.setattr(routes, "discover", silent)
        page = client.post(URL, data={**FORM, "action": "read", "model": "old", "context": "131072"}).text
        assert 'value="new"' in page and 'value="32768"' in page and "131072" not in page  # that was the old model's
    monkeypatch.undo()
    with local(make_app(tmp_path)) as client:
        assert client.post(URL, data={**FORM, "action": "read", "url": "http://8.8.8.8/v1"}).status_code == 422
    assert not (tmp_path / "home" / "config.json").exists()


def test_a_test_runs_in_the_background_and_its_result_is_shown(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    release = asyncio.Event()

    async def run(_home: Path, server, _projects) -> Record:
        await release.wait()
        return Record(server.model, fingerprint(server), "Pi 1, srt 1", system_version(), "2026-12-30T00:00:00Z",
                      (Step("Answer", False, "<i>no</i>"),))

    with local(app) as client:
        app.state.run_model_server_test = run
        client.post(URL, data=FORM)
        server_id, = saved(tmp_path)
        started = client.post(f"{URL}/{server_id}/test").text
        assert "Testing…" in started and 'hx-trigger="every 2s"' in started
        client.post(URL, data={**FORM, "name": "Second"})
        second = next(key for key in saved(tmp_path) if key != server_id)
        assert " disabled" in client.get(f"{URL}/{second}/test").text
        assert "HX-Trigger-After-Swap" not in client.get(f"{URL}/{server_id}/test?polling=1").headers
        assert client.post(f"{URL}/{server_id}/test").status_code == 409
        assert client.post(f"{URL}/{server_id}/remove").status_code == 409
        client.portal.call(release.set)
        client.portal.call(asyncio.wait_for, asyncio.shield(app.state.model_server_test.task), 5)
        ended = client.get(f"{URL}/{server_id}/test?polling=1")
        shown = ended.text
        assert "Test failed" in shown and "&lt;i&gt;no&lt;/i&gt;" in shown and "every 2s" not in shown
        assert ended.headers["HX-Trigger-After-Swap"] == "model-server-test"  # renews the other rows' buttons
        renewed = client.get(f"{URL}/{second}/test")
        assert " disabled" not in renewed.text and "HX-Trigger-After-Swap" not in renewed.headers
        client.post(URL, data={**FORM, "id": server_id, "context": "40000"})
        assert "Not tested with these settings" in client.get("/settings/agents").text


def test_a_test_that_breaks_says_so_and_shutdown_stops_a_running_one(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    stopped = []

    async def broken(_home: Path, _server, _projects) -> Record:
        raise RuntimeError("secret detail")

    async def endless(_home: Path, _server, _projects) -> Record:
        try:
            await asyncio.Event().wait()
        finally:
            stopped.append(True)

    with local(app) as client:
        client.post(URL, data=FORM)
        server_id, = saved(tmp_path)
        app.state.run_model_server_test = broken
        client.post(f"{URL}/{server_id}/test")
        client.portal.call(asyncio.wait_for, asyncio.shield(app.state.model_server_test.task), 5)
        shown = client.get(f"{URL}/{server_id}/test").text
        assert "The test stopped: RuntimeError" in shown and "secret detail" not in shown
        app.state.run_model_server_test = endless
        client.post(f"{URL}/{server_id}/test")
        client.get(f"{URL}/{server_id}/test")
    assert stopped == [True]


def test_an_old_pass_never_stands_in_for_a_newer_test(tmp_path: Path, monkeypatch) -> None:
    app = make_app(tmp_path)

    async def passes(_home: Path, server, projects) -> Record:
        assert projects() == ()
        return passed(server)

    async def fails(_home: Path, server, _projects) -> Record:
        return Record(server.model, fingerprint(server), "", system_version(), "2026-12-31T00:00:00Z", (Step("Programs", False, "gone"),))

    def full(*_args) -> None:
        raise OSError("disk full")

    def tested() -> str:
        client.post(f"{URL}/{server_id}/test")
        client.portal.call(asyncio.wait_for, asyncio.shield(app.state.model_server_test.task), 5)
        return client.get(f"{URL}/{server_id}/test").text

    monkeypatch.setattr(routes, "installed_versions", lambda: VERSIONS)  # not those of this machine
    with local(app) as client:
        client.post(URL, data=FORM)
        server_id, = saved(tmp_path)
        app.state.run_model_server_test = passes
        assert "Test passed" in tested()
        app.state.run_model_server_test = fails
        with monkeypatch.context() as patch:
            patch.setattr(routes, "save_record", full)
            shown = tested()
            assert "Test failed" in shown and "could not be saved" in shown and "Test passed" not in shown
        app.state.model_server_test.unsaved.clear()  # as after a restart
        assert "Not tested with these settings" in client.get("/settings/agents").text
        app.state.run_model_server_test = passes
        tested()
        with monkeypatch.context() as patch:
            patch.setattr(routes, "forget_record", full)
            shown = tested()
            assert "Nothing was tested" in shown and "Test passed" not in shown
        app.state.model_server_test.unsaved.clear()
        results = tmp_path / "home/providers/pi/tests.json"
        for place in (results, results.parent):  # there, but it can't be read
            mode, last = place.stat().st_mode, app.state.model_server_test.task
            place.chmod(0)
            try:
                shown = client.post(f"{URL}/{server_id}/test").text
            finally:
                place.chmod(mode)
            assert "Nothing was tested" in shown and "Testing…" not in shown and app.state.model_server_test.task is last
        results.write_bytes(b'{"cut')
        shown = client.post(f"{URL}/{server_id}/test").text
        assert "are damaged" in shown and str(results) in shown and "Nothing was tested" in shown
        assert app.state.model_server_test.task is last and results.read_bytes() == b'{"cut'
        results.unlink()  # what the message asks for
        assert "Test passed" in tested()


VERSIONS = "Pi 1, srt 1"


def passed(server) -> Record:
    return Record(server.model, fingerprint(server), VERSIONS, system_version(), "2026-12-30T00:00:00Z",
                  tuple(Step(name, True) for name in STEPS))


def test_the_old_pass_is_gone_before_a_new_test_is_announced(tmp_path: Path, monkeypatch) -> None:
    app = make_app(tmp_path)
    reached, release, real = threading.Event(), threading.Event(), routes.forget_record
    home, answers = tmp_path / "home", []

    def slow(*args) -> None:
        reached.set()
        release.wait(5)
        real(*args)

    async def endless(*_args) -> Record:
        await asyncio.Event().wait()

    with local(app) as client:
        client.post(URL, data=FORM)
        server_id, = saved(tmp_path)
        save_record(home, server_id, passed(read_servers(home)[0][server_id]))
        monkeypatch.setattr(routes, "forget_record", slow)
        app.state.run_model_server_test = endless
        asking = threading.Thread(target=lambda: answers.append(client.post(f"{URL}/{server_id}/test").text))
        asking.start()
        assert reached.wait(5)
        assert read_records(home) and answers == [] and app.state.model_server_test.task is None
        assert client.post(f"{URL}/{server_id}/test").status_code == 409  # the place is taken already
        assert client.post(f"{URL}/{server_id}/remove").status_code == 409
        release.set()
        asking.join(5)
        assert "Testing…" in answers[0] and read_records(home) == {}
    monkeypatch.setattr(routes, "installed_versions", lambda: VERSIONS)
    with local(make_app(tmp_path)) as client:  # Delibra was stopped during the test
        assert "Not tested with these settings" in client.get("/settings/agents").text


def test_a_server_being_removed_cannot_be_tested(tmp_path: Path, monkeypatch) -> None:
    app = make_app(tmp_path)
    reached, release, real, answers = threading.Event(), threading.Event(), routes.remove_server, {}

    def slow(*args) -> None:
        reached.set()
        release.wait(5)
        real(*args)

    def ask(name: str) -> threading.Thread:
        thread = threading.Thread(target=lambda: answers.update(
            {name: client.post(f"{URL}/{server_id}/{name}", follow_redirects=False).status_code}))
        thread.start()
        return thread

    monkeypatch.setattr(routes, "remove_server", slow)
    with local(app) as client:
        client.post(URL, data=FORM)
        server_id, = saved(tmp_path)
        removing = ask("remove")
        assert reached.wait(5)
        testing = ask("test")
        testing.join(0.3)
        assert answers == {}  # the test waits for the removal
        release.set()
        removing.join(5)
        testing.join(5)
        assert answers == {"remove": 303, "test": 404} and app.state.model_server_test.task is None


def test_a_test_that_ends_while_its_row_is_drawn_leaves_no_dead_button(tmp_path: Path, monkeypatch) -> None:
    app = make_app(tmp_path)
    release = asyncio.Event()

    async def run(_home: Path, server, _projects) -> Record:
        await release.wait()
        return passed(server)

    def ends_meanwhile() -> str:
        client.portal.call(release.set)
        client.portal.call(asyncio.wait_for, asyncio.shield(app.state.model_server_test.task), 5)
        return "Pi 1, srt 1"

    with local(app) as client:
        client.post(URL, data=FORM)
        server_id, = saved(tmp_path)
        app.state.run_model_server_test = run
        client.post(f"{URL}/{server_id}/test")
        with monkeypatch.context() as patch:
            patch.setattr(routes, "installed_versions", ends_meanwhile)
            drawn = client.get(f"{URL}/{server_id}/test?polling=1")
        assert "every 2s" in drawn.text and "HX-Trigger-After-Swap" not in drawn.headers  # still polls, so it asks again
        monkeypatch.setattr(routes, "installed_versions", lambda: "Pi 1, srt 1")
        ended = client.get(f"{URL}/{server_id}/test?polling=1")
        assert "Test passed" in ended.text and ended.headers["HX-Trigger-After-Swap"] == "model-server-test"


def test_a_form_whose_server_was_removed_can_be_saved_as_a_new_one(tmp_path: Path) -> None:
    with local(make_app(tmp_path)) as client:
        refused = client.post(URL, data={**FORM, "id": f"server-{'a' * 32}"})
        assert refused.status_code == 422 and "removed in the meantime" in refused.text and 'name="id" value=""' in refused.text
        assert f"server-{'a' * 32}" not in refused.text


def test_an_empty_number_is_never_saved_as_zero(tmp_path: Path) -> None:
    with local(make_app(tmp_path)) as client:
        for name, label in (("retries", "Retries"), ("parallel", "Parallel turns"), ("context", "Context size")):
            answer = client.post(URL, data={**FORM, name: ""})
            assert answer.status_code == 422 and f"{label} must be a whole number" in answer.text


def test_an_unsaved_result_may_go_while_its_row_is_drawn(tmp_path: Path, monkeypatch) -> None:
    app, real = make_app(tmp_path), routes.current
    with local(app) as client:
        client.post(URL, data=FORM)
        server_id, = saved(tmp_path)
        unsaved = app.state.model_server_test.unsaved
        unsaved[server_id] = (routes._failed(read_servers(tmp_path / "home")[0][server_id], "Nothing was tested"), "Full disk")

        def replaced(*args) -> bool:
            unsaved.pop(server_id, None)  # a new test starts at this moment
            return real(*args)

        monkeypatch.setattr(routes, "current", replaced)
        assert "Full disk" in client.get(f"{URL}/{server_id}/test").text
