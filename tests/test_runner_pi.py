"""Chat turns of Pi agents: on the user's model server, in Pi's own session, in the sandbox."""

from __future__ import annotations

import asyncio
from dataclasses import replace
import json
from pathlib import Path

import pytest

from app import pi_sessions, pi_turns
from app.download_manager import DownloadManager
from app.model_servers import remove_server
from app.storage import ConflictError, StorageError
from app.turn_setup import STATELESS_CONTINUATION_WARNING
from tests.pi_agents import Setup, calls, pass_test, pi_agent, rules
from tests.platform_marks import MAC
from tests.test_pi_sandbox import SERVER

NEW_URL = "http://192.168.1.11:8080/v1"


async def until(condition) -> None:
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(0.01)


def events(setup: Setup, key) -> list[str]:
    return [event.data for event in setup.runner._active[key].replay if event.kind == "progress"]


@pytest.mark.asyncio
async def test_a_chat_goes_on_in_pis_own_session(tmp_path: Path, monkeypatch) -> None:
    setup = Setup(tmp_path, monkeypatch)
    first = await setup.reply("Hi")
    assert (first.status, first.error, first.warnings, first.model) == ("complete", None, [], "qwen")
    assert (first.usage.input_tokens, first.usage.output_tokens) == (10, 5)
    agent = setup.agent()
    assert agent.server_url == SERVER.url and agent.cli_session_id
    assert (agent.context_observation.used_tokens, agent.context_observation.context_window) == (15, 32_768)
    second = await setup.reply("Go on")
    text = (setup.store.rounds_dir(agent.id) / "round-02.md").read_text()
    assert (second.status, text, second.warnings) == ("complete", "continued", [])
    assert calls(tmp_path)[1]["prompt"] == "Go on"
    system = calls(tmp_path)[1]["argv"][calls(tmp_path)[1]["argv"].index("--append-system-prompt") + 1]
    assert "Role" in system and "32,768 tokens" in system
    assert list((setup.home / "providers/pi/launches").iterdir()) == []


@pytest.mark.asyncio
async def test_the_sandbox_opens_what_the_prompts_name_and_no_other_project(tmp_path: Path, monkeypatch) -> None:
    setup = Setup(tmp_path, monkeypatch)
    other, real = tmp_path / "link", tmp_path / "other"
    real.mkdir()
    other.symlink_to(real)
    setup.registry.register("Other", other)
    (tmp_path / "project/out").mkdir()
    setup.store.create_session(replace(pi_agent("Two", "b"), writable_roots=["out"]))
    await setup.reply("Hi", "b")
    files, private = rules(tmp_path)["filesystem"], tmp_path / "project/.delibra"
    workspace = str(setup.store.workspace_dir("b" * 32))
    assert {str(private / name) for name in ("notes.json", "questions.json", "skills")} <= set(files["allowRead"])
    assert str(real) in files["denyRead"] and str(setup.home) in files["denyRead"]
    assert str(tmp_path / "project") in files["allowRead"] and str(tmp_path / "project") not in files["denyRead"]
    assert {workspace, str(tmp_path / "project/out")} <= set(files["allowWrite"])
    assert str(private) not in files["allowWrite"] and f"{workspace}/inputs" in files["denyWrite"]
    assert rules(tmp_path)["network"]["allowedDomains"] == ["192.168.1.10:8080"]


@pytest.mark.asyncio
@pytest.mark.parametrize("downloads", [False, True])
async def test_a_moved_project_goes_on_from_the_saved_history(tmp_path: Path, monkeypatch, downloads: bool) -> None:
    setup = Setup(tmp_path, monkeypatch)
    if downloads:  # then the turn also chooses how its requests travel
        setup.runner.downloads = DownloadManager(setup.runner.settings, {})
    await setup.reply("Hi")
    old = setup.agent().cli_session_id
    place = pi_sessions.folder(setup.home, SERVER.id, setup.project.id, "a" * 32)
    file, = place.iterdir()
    file.write_text(json.dumps({"type": "session", "id": old, "cwd": "/elsewhere"}) + "\n")
    second = await setup.reply("Go on")
    assert STATELESS_CONTINUATION_WARNING in second.warnings and "Staged history files" in calls(tmp_path)[1]["prompt"]
    assert setup.agent().cli_session_id != old
    assert [item.name for item in place.iterdir()] == [f"2026_{setup.agent().cli_session_id}.jsonl"]  # the old one is gone


@pytest.mark.asyncio
async def test_a_turn_is_refused_before_it_exists(tmp_path: Path, monkeypatch) -> None:
    setup = Setup(tmp_path, monkeypatch)

    async def refused(said: str) -> None:
        with pytest.raises(StorageError, match=said):
            await setup.send("Hi")
        assert setup.agent().rounds == [] and setup.agent().server_url == ""

    setup.save(replace(SERVER, enabled=False))
    await refused("switched off")
    setup.save(replace(SERVER, context=65_536))
    await refused("has not been tested with the present settings")
    setup.save(SERVER)
    pass_test(setup.home, SERVER, setup.tools, ok=False)
    await refused("last test of qwen .* failed")
    pass_test(setup.home, SERVER, setup.tools)
    failed = replace(json_record(setup), steps=())
    setup.runner.pi._unsaved = lambda _server: failed  # a newer result that could not be saved
    await refused("last test of qwen .* failed")
    setup.runner.pi._unsaved = lambda _server: None
    agent = setup.agent()
    agent.model = "other"
    setup.store.save_session(agent)
    await refused("other on the model server")
    remove_server(setup.home, SERVER.id)
    await refused("was removed")
    assert calls(tmp_path) == []


def json_record(setup: Setup):
    from app.pi_server_test import read_record, read_records
    return read_record(read_records(setup.home), SERVER, setup.tools.versions)


@pytest.mark.asyncio
async def test_a_chat_goes_to_a_new_address_only_when_the_user_agreed(tmp_path: Path, monkeypatch) -> None:
    setup = Setup(tmp_path, monkeypatch)
    await setup.reply("Hi")
    moved = replace(SERVER, url=NEW_URL)
    setup.save(moved)
    pass_test(setup.home, moved, setup.tools)
    with pytest.raises(StorageError, match="Continue here"):
        await setup.send("Go on")
    assert setup.agent().server_url == SERVER.url and len(setup.agent().rounds) == 1
    setup.save(replace(moved, on_change="continue"))
    assert (await setup.reply("Go on")).status == "complete"
    assert setup.agent().server_url == NEW_URL
    assert rules(tmp_path)["network"]["allowedDomains"] == ["192.168.1.11:8080"]


@pytest.mark.asyncio
async def test_a_turn_waits_for_the_server_and_its_time_starts_then(tmp_path: Path, monkeypatch) -> None:
    setup = Setup(tmp_path, monkeypatch)
    setup.runner.settings = replace(setup.runner.settings, run_timeout=1)
    setup.save(replace(SERVER, timeout=60))
    setup.store.create_session(pi_agent("Two", "b"))
    first = await setup.send("HOLD")
    setup.save(SERVER)  # the second turn gets Delibra's own limit of one second
    second = await setup.send("Hi", "b")
    await until(lambda: events(setup, second))
    assert events(setup, second) == ["Waiting for the model server: 1 before this turn"] and setup.runner.waiting(second)
    assert setup.runner.server_in_use(SERVER.id)
    with pytest.raises(ConflictError):
        await setup.runner.extend_timeout(second, 5, "current", 0)
    before = setup.runner.timeout_snapshot(second).deadline_at
    await asyncio.sleep(1.1)
    (tmp_path / "tools/go").touch()
    assert (await setup.runner.wait(first)).status == "complete"
    record = await setup.runner.wait(second)
    assert (record.status, record.error) == ("complete", None) and record.timeout.deadline_at > before
    assert setup.agent("b").rounds[0].timeout.deadline_at == record.timeout.deadline_at
    assert not setup.runner.server_in_use(SERVER.id) and setup.runner.pi.places.busy == {}


@pytest.mark.asyncio
async def test_a_waiting_turn_can_be_cancelled_and_uses_what_holds_when_it_starts(tmp_path: Path, monkeypatch) -> None:
    setup = Setup(tmp_path, monkeypatch)
    for name, letter in (("Two", "b"), ("Three", "c")):
        setup.store.create_session(pi_agent(name, letter))
    first = await setup.send("HOLD")
    second, third = await setup.send("Hi", "b"), await setup.send("Hi", "c")
    await until(lambda: events(setup, second) and events(setup, third))
    await setup.runner.cancel(second)
    cancelled = setup.agent("b").rounds[0]
    assert (cancelled.status, cancelled.warnings) == ("cancelled", [])
    moved = replace(SERVER, url=NEW_URL)
    setup.save(moved)
    pass_test(setup.home, moved, setup.tools)
    (tmp_path / "tools/go").touch()
    assert (await setup.runner.wait(first)).status == "complete"
    refused = await setup.runner.wait(third)
    assert refused.status == "error" and "Continue here" in refused.error
    assert len(calls(tmp_path)) == 1  # nothing was sent to the new address


@pytest.mark.asyncio
async def test_a_turn_stopped_while_pi_runs_leaves_nothing(tmp_path: Path, monkeypatch) -> None:
    setup = Setup(tmp_path, monkeypatch)
    key = await setup.send("HOLD")
    await until(lambda: calls(tmp_path))
    await setup.runner.cancel(key)
    assert setup.agent().rounds[0].status == "cancelled"
    setup.save(replace(SERVER, timeout=1))
    slow = await setup.reply("HOLD")
    assert (slow.status, slow.error) == ("error", "agent timed out after 1 seconds")
    key = await setup.send("HOLD")
    await until(lambda: len(calls(tmp_path)) == 3)
    await setup.runner.shutdown()
    assert setup.agent().rounds[2].status == "cancelled"
    assert list((setup.home / "providers/pi/launches").iterdir()) == [] and setup.runner.pi.places.busy == {}


@pytest.mark.asyncio
async def test_an_error_of_the_server_is_never_taken_for_a_quota_or_a_login(tmp_path: Path, monkeypatch) -> None:
    setup = Setup(tmp_path, monkeypatch)
    failed = await setup.reply("FAIL")
    assert (failed.status, failed.error, failed.error_category) == ("error", "429 rate limit, please login", "permanent")
    assert failed.usage.input_tokens == 10
    other = tmp_path / "tools"
    setup.registry.register("Tools", other)  # Pi could change the program that shuts it in
    refused = await setup.reply("Hi")
    assert refused.status == "error" and "overlaps a project" in refused.error


@pytest.mark.asyncio
async def test_a_summary_is_made_outside_the_chats_session(tmp_path: Path, monkeypatch) -> None:
    setup = Setup(tmp_path, monkeypatch)
    await setup.reply("Hi")
    record = await setup.runner.wait(await setup.runner.compact(setup.project.id, "a" * 32))
    assert record.status == "complete" and "--no-session" in calls(tmp_path)[1]["argv"]
    assert setup.agent().context_summary.model == "qwen" and setup.agent().cli_session_id is None

    def kept() -> list[str]:
        return [item.name for item in pi_sessions.folder(setup.home, SERVER.id, setup.project.id, "a" * 32).iterdir()]

    assert kept() == []  # Pi's own chat holds what the summary replaced
    await setup.reply("Go on")
    assert kept() == [f"2026_{setup.agent().cli_session_id}.jsonl"]
    await setup.runner.clear_context(setup.project.id, "a" * 32)
    assert kept() == []


async def one_turn_waits(setup: Setup, **agent: object):
    """Two chats in Pi's own sessions; the second waits for the server with its next message."""

    setup.store.create_session(pi_agent("Two", "b", **agent))
    await setup.reply("Hi", "b")
    first = await setup.send("HOLD")
    second = await setup.send("More", "b")
    await until(lambda: events(setup, second) and len(calls(setup.tmp_path)) == 2)
    return first, second


async def refused_after_the_wait(setup: Setup, first, second, said: str) -> None:
    (setup.tmp_path / "tools/go").touch()
    assert (await setup.runner.wait(first)).status == "complete"
    refused = await setup.runner.wait(second)
    assert refused.status == "error" and said in refused.error
    assert len(calls(setup.tmp_path)) == 2 and setup.runner.pi.places.busy == {}


@pytest.mark.asyncio
async def test_a_session_lost_during_the_wait_is_not_replaced_by_an_empty_chat(tmp_path: Path, monkeypatch) -> None:
    setup = Setup(tmp_path, monkeypatch)
    first, second = await one_turn_waits(setup)
    for file in pi_sessions.folder(setup.home, SERVER.id, setup.project.id, "b" * 32).iterdir():
        file.unlink()
    await refused_after_the_wait(setup, first, second, "send it again")
    again = await setup.reply("More", "b")
    assert again.status == "complete" and STATELESS_CONTINUATION_WARNING in again.warnings
    assert "Staged history files" in calls(tmp_path)[2]["prompt"]


@pytest.mark.asyncio
async def test_a_context_changed_during_the_wait_is_not_told_wrongly(tmp_path: Path, monkeypatch) -> None:
    setup = Setup(tmp_path, monkeypatch)
    first, second = await one_turn_waits(setup)
    smaller = replace(SERVER, context=16_384)
    setup.save(smaller)
    pass_test(setup.home, smaller, setup.tools)
    await refused_after_the_wait(setup, first, second, "context size of its server was changed")
    assert (await setup.reply("More", "b")).status == "complete"
    assert "16,384 tokens" in " ".join(calls(tmp_path)[2]["argv"])


@pytest.mark.asyncio
async def test_writable_folders_changed_during_the_wait_end_the_turn(tmp_path: Path, monkeypatch) -> None:
    setup = Setup(tmp_path, monkeypatch)
    for name in ("out", "new"):
        (tmp_path / "project" / name).mkdir()
    setup.store.set_writable_roots(["out"])
    first, second = await one_turn_waits(setup)
    setup.store.set_writable_roots(["new"])
    await refused_after_the_wait(setup, first, second, "folders it may write were changed while the turn waited; send it again")
    assert (await setup.reply("More", "b")).status == "complete"
    assert str(tmp_path / "project/new") in rules(tmp_path)["filesystem"]["allowWrite"]


@pytest.mark.asyncio
async def test_a_waiting_turn_follows_its_server_when_the_user_chose_so(tmp_path: Path, monkeypatch) -> None:
    setup = Setup(tmp_path, monkeypatch)
    first, second = await one_turn_waits(setup)
    moved = replace(SERVER, url=NEW_URL, on_change="continue")
    setup.save(moved)
    pass_test(setup.home, moved, setup.tools)
    (tmp_path / "tools/go").touch()
    assert [(await setup.runner.wait(key)).status for key in (first, second)] == ["complete"] * 2
    assert rules(tmp_path)["network"]["allowedDomains"] == ["192.168.1.11:8080"]
    assert setup.agent("b").server_url == NEW_URL and setup.runner.pi.places.busy == {}


@MAC
@pytest.mark.asyncio
async def test_a_project_renamed_only_in_capitals_goes_on_from_the_saved_history(tmp_path: Path, monkeypatch) -> None:
    setup = Setup(tmp_path, monkeypatch)
    await setup.reply("Hi")
    (tmp_path / "project").rename(tmp_path / "Project")
    record = await setup.reply("Go on")
    assert record.status == "complete" and STATELESS_CONTINUATION_WARNING in record.warnings
    assert "Staged history files" in calls(tmp_path)[1]["prompt"]
    assert (await setup.reply("And on")).warnings == []


@pytest.mark.asyncio
async def test_only_files_of_this_projects_own_record_can_be_opened_by_name(tmp_path: Path, monkeypatch) -> None:
    setup = Setup(tmp_path, monkeypatch)
    await setup.reply("Hi")
    (tmp_path / "other").mkdir()
    (tmp_path / "other/secret.md").write_text("SECRET")
    own = setup.store.root / "manifest.json"
    workspace = setup.store.workspace_dir("a" * 32)
    # As a damaged run.json could name them: another project, this one, its whole record, and every chat in it.
    named = [setup.store.project_path / name for name in (str(own), str(tmp_path / "other/secret.md"), "", ".delibra", ".delibra/sessions")]
    launch = await setup.runner.pi.launch(
        setup.runner.pi.ready(setup.agent()), setup.store, setup.agent(), [], workspace=workspace, writable=(),
        keep_session=False, resume_id=None, shown=named)
    try:
        policy = json.loads(Path(launch.argv[launch.argv.index("--settings") + 1]).read_text())
    finally:
        launch.remove()
    opened = policy["filesystem"]["allowRead"]
    assert str(own) in opened and str(workspace) in opened
    assert str(tmp_path / "other/secret.md") not in opened and str(setup.store.root) not in opened
    assert str(setup.store.sessions_root) not in opened


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["out", "workspace"])
async def test_a_folder_changed_before_the_start_opens_nothing(tmp_path: Path, monkeypatch, changed: str) -> None:
    setup = Setup(tmp_path, monkeypatch)
    (tmp_path / "project/out").mkdir()
    (tmp_path / "private").mkdir()
    setup.store.create_session(pi_agent("Two", "b", writable_roots=["out"]))
    place = tmp_path / "project/out" if changed == "out" else setup.store.workspace_dir("b" * 32)
    real = pi_turns.locate

    async def slow(*arguments):  # looking the address up takes a moment
        place.rename(tmp_path / "before")
        place.symlink_to(tmp_path / "private")
        return await real(*arguments)

    monkeypatch.setattr(pi_turns, "locate", slow)
    refused = await setup.reply("Hi", "b")
    assert refused.status == "error" and "symlink" in refused.error
    assert calls(tmp_path) == [] and not (tmp_path / "tools/rules.jsonl").exists()


@pytest.mark.asyncio
async def test_a_turn_whose_downloads_cannot_begin_leaves_nothing(tmp_path: Path, monkeypatch) -> None:
    setup = Setup(tmp_path, monkeypatch)
    setup.runner.downloads = DownloadManager(setup.runner.settings, {})

    def broken(_turn) -> None:
        raise OverflowError("a damaged download list")

    with monkeypatch.context() as patch:
        patch.setattr(setup.runner.downloads, "begin_turn", broken)
        with pytest.raises(OverflowError):
            await setup.send("Hi")
    assert setup.runner._active == {} and setup.agent().status == "error"
    assert [item.status for item in setup.agent().rounds] == ["error"] and calls(tmp_path) == []
    async with asyncio.timeout(5):
        assert (await setup.reply("Again")).status == "complete"
        await setup.runner.shutdown()
