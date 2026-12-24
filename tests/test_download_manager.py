import asyncio, json
from dataclasses import replace
from pathlib import Path
import pytest
from app.coding import DownloadPolicy
from app.config import Settings
from app.download_fetch import FetchError, FetchResult
from app.download_manager import DownloadManager, DownloadTurn
from app.download_model_check import CheckError
from app.doc_convert import ConvertResult
from app.download_rules import converted_output
from app.download_store import DownloadStore
from app.questions import prepare_spool
from app.storage import StorageError
from tests.platform_marks import MAC

class FakeFetcher:
    def __init__(self, fail=None): self.calls, self.fail = [], fail
    async def fetch(self, url, *, check_first, project_root, folder, filename, request_id, budget, on_type=None, expected=None):
        self.calls.append((url, check_first))
        if self.fail: raise FetchError(self.fail)
        granted = await budget.reserve(3); await budget.release(granted - 3)
        return FetchResult(url, f"{folder}/a.org/x.pdf", "ab" * 32, 3, "pdf")

def setup(tmp_path, *, approval="manual", model_check=False, fetcher=None, check=None,
          commands=None):
    settings = Settings(home=tmp_path / "home")
    project = tmp_path / "project"; project.mkdir(parents=True)
    root = project / ".delibra"; root.mkdir()
    temp = tmp_path / "temp"; (temp / "downloads" / "requests").mkdir(parents=True)
    manager = DownloadManager(settings, {"claude": "claude", "codex": "codex"} if commands is None else commands,
                              fetcher=fetcher or FakeFetcher(), model_check=check)
    turn = DownloadTurn(project_id="p1", project_root=project, store_root=root, temp_dir=temp,
                        auto_run=1, cycle=1, round_n=2, agent="s" * 32, agent_name="Alpha",
                        session_id="s" * 32, policy=DownloadPolicy(enabled=True, folder="raw", approval=approval, model_check=model_check))
    return manager, turn

def drop(turn, name, **fields):
    (turn.temp_dir / "downloads" / "requests" / f"{name}.json").write_text(json.dumps(fields))

def status(turn):
    return json.loads((turn.temp_dir / "downloads" / "status.json").read_text())["requests"]

async def drain(manager):
    await manager.idle()

@pytest.mark.asyncio
async def test_manual_waits_for_approval_then_downloads(tmp_path):
    manager, turn = setup(tmp_path)
    manager.begin_turn(turn)
    drop(turn, "a", url="https://arxiv.org/pdf/1706.03762", purpose="paper")
    manager.harvest(turn, final=False); await drain(manager)
    assert [r["state"] for r in status(turn)] == ["awaiting"]
    assert manager.turn_awaiting(turn) == ["D1"]
    manager.approve(turn.project_root, turn.store_root, "D1"); await drain(manager)
    assert status(turn)[0]["state"] == "downloaded"
    assert (turn.project_root / "raw" / "index.md").exists()
    await manager.stop_watch(turn)

@pytest.mark.asyncio
async def test_automatic_downloads_without_action_and_refuses_flagged(tmp_path):
    fetcher = FakeFetcher()
    manager, turn = setup(tmp_path, approval="automatic", fetcher=fetcher)
    manager.begin_turn(turn)
    drop(turn, "a", url="https://arxiv.org/pdf/1"); drop(turn, "b", url="https://u:p@a.org/x")
    manager.harvest(turn, final=True); await drain(manager)
    states = {r["id"]: (r["state"], r["url"]) for r in status(turn)}
    assert states["D1"][0] == "downloaded"
    assert states["D2"] == ("refused", "(URL hidden)")
    manager.allow(turn.project_root, turn.store_root, "D2"); await drain(manager)
    assert fetcher.calls[-1] == ("https://u:p@a.org/x", False)

@pytest.mark.asyncio
async def test_bad_spool_files_warn_and_create_nothing(tmp_path):
    manager, turn = setup(tmp_path)
    manager.begin_turn(turn)
    (turn.temp_dir / "downloads" / "requests" / "big.json").write_bytes(b"x" * 20000)
    drop(turn, "long", url="https://a.org/" + "a" * 5000)
    manager.harvest(turn, final=True)
    assert DownloadStore(turn.store_root).load().requests == []
    assert len(manager.turn_warnings(turn)) == 2

@pytest.mark.asyncio
async def test_model_check_flags_and_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setattr("app.download_manager.BATCH_WINDOW_SECONDS", 0)  # batching is not under test
    async def check(provider, executable, model, items, work_root, prompts=None):
        return {rid: ("flag", "looks encoded") for rid, _ in items}
    manager, turn = setup(tmp_path, approval="automatic", model_check=True, check=check)
    manager.begin_turn(turn); drop(turn, "a", url="https://a.org/x.pdf")
    manager.harvest(turn, final=True); await manager.settle(turn); await drain(manager)
    assert status(turn)[0] == {"id": "D1", "request": "a.json", "url": "(URL hidden)", "state": "refused",
                               "reason": "flagged by model check"}
    assert DownloadStore(turn.store_root).get("D1").check_note == "looks encoded"
    async def broken(*args, **kwargs): raise CheckError("model check unavailable: timed out")
    manager2, turn2 = setup(tmp_path / "2", approval="automatic", model_check=True, check=broken)
    manager2.begin_turn(turn2); drop(turn2, "a", url="https://a.org/x.pdf")
    manager2.harvest(turn2, final=True); await manager2.settle(turn2)
    assert status(turn2)[0]["reason"] == "model check unavailable: timed out"

@pytest.mark.asyncio
async def test_each_model_check_reads_the_prompts_and_fails_closed_on_an_invalid_one(tmp_path, monkeypatch):
    monkeypatch.setattr("app.download_manager.BATCH_WINDOW_SECONDS", 0)  # batching is not under test
    from app.prompts import PromptError, Prompts

    seen = []

    async def check(provider, executable, model, items, work_root, prompts=None):
        seen.append(prompts.render("model_check", answer_format="FORMAT"))
        return {rid: ("allow", "") for rid, _ in items}

    loads = iter([Prompts({"model_check": "Edited check. {answer_format}"}, {})])

    def loader():
        prompts = next(loads, None)
        if prompts is None:
            raise PromptError("URL model check prompt is invalid: x; fix it in Settings")
        return prompts

    manager, turn = setup(tmp_path, approval="automatic", model_check=True, check=check)
    turn.prompts_loader = loader
    manager.begin_turn(turn); drop(turn, "a", url="https://a.org/x.pdf")
    manager.harvest(turn, final=False); await manager.settle(turn); await drain(manager)
    drop(turn, "b", url="https://a.org/y.pdf")
    manager.harvest(turn, final=True); await manager.settle(turn); await drain(manager)
    assert seen == ["Edited check. FORMAT"]
    assert status(turn)[1]["reason"] == (
        "model check unavailable: URL model check prompt is invalid: x; fix it in Settings"
    )

@pytest.mark.parametrize(("commands", "error", "reason"), [
    ({}, None, "model check unavailable: the CLI is not configured"),
    (None, RuntimeError("boom"), "model check unavailable: unexpected error"),
])
@pytest.mark.asyncio
async def test_an_unconfigured_or_crashing_check_refuses(tmp_path, monkeypatch, commands, error, reason):
    # Plan review B1: never leave a record `checking`.
    monkeypatch.setattr("app.download_manager.BATCH_WINDOW_SECONDS", 0)
    async def check(*args):
        raise error
    manager, turn = setup(tmp_path, approval="automatic", model_check=True, check=check, commands=commands)
    manager.begin_turn(turn); drop(turn, "a", url="https://a.org/x.pdf")
    manager.harvest(turn, final=True); await manager.settle(turn)
    assert status(turn)[0]["state"] == "refused" and status(turn)[0]["reason"] == reason

@pytest.mark.asyncio
async def test_check_chunks_run_concurrently(tmp_path, monkeypatch):
    # Plan review B4: 45 requests are three calls in flight at once.
    monkeypatch.setattr("app.download_manager.BATCH_WINDOW_SECONDS", 0)
    started, all_in = [], asyncio.Event()
    async def check(provider, executable, model, items, work_root, prompts=None):
        started.append(len(items))
        if len(started) == 3:
            all_in.set()
        await asyncio.wait_for(all_in.wait(), 2)
        return {rid: ("allow", "") for rid, _ in items}
    manager, turn = setup(tmp_path, model_check=True, check=check)
    manager.begin_turn(turn)
    for n in range(45):
        drop(turn, f"r{n}", url=f"https://a.org/{n}.pdf")
    manager.harvest(turn, final=True); await manager.settle(turn)
    assert sorted(started) == [5, 20, 20]
    assert {r["state"] for r in status(turn)} == {"awaiting"}

@pytest.mark.asyncio
async def test_settle_leaves_nothing_checking(tmp_path, monkeypatch):
    # Plan review B4: a slow check cannot outlive the turn's pause decision.
    monkeypatch.setattr("app.download_manager.BATCH_WINDOW_SECONDS", 0)
    monkeypatch.setattr("app.download_manager.SETTLE_SECONDS", 0.2)
    async def slow(*args, **kwargs):
        await asyncio.sleep(30)
    manager, turn = setup(tmp_path, approval="automatic", model_check=True, check=slow)
    manager.begin_turn(turn)
    for n in range(64):
        drop(turn, f"r{n}", url=f"https://a.org/{n}.pdf")
    manager.harvest(turn, final=True); await manager.settle(turn)
    records = status(turn)
    assert len(records) == 64
    assert {(r["state"], r["reason"]) for r in records} == {("refused", "model check unavailable: timed out")}

@pytest.mark.asyncio
async def test_failed_downloads_retry(tmp_path):
    fetcher = FakeFetcher(fail="HTTP 404")
    manager, turn = setup(tmp_path, approval="automatic", fetcher=fetcher)
    manager.begin_turn(turn); drop(turn, "a", url="https://a.org/x.pdf")
    manager.harvest(turn, final=True); await drain(manager)
    assert status(turn)[0] == {"id": "D1", "request": "a.json", "url": "https://a.org/x.pdf", "state": "failed", "reason": "HTTP 404"}
    fetcher.fail = None
    manager.retry(turn.project_root, turn.store_root, "D1"); await drain(manager)
    assert status(turn)[0]["state"] == "downloaded"

@pytest.mark.asyncio
async def test_actions_refuse_wrong_states(tmp_path):
    manager, turn = setup(tmp_path)
    manager.begin_turn(turn); drop(turn, "a", url="https://a.org/x.pdf")
    manager.harvest(turn, final=True)
    with pytest.raises(Exception, match="not refused"):
        manager.allow(turn.project_root, turn.store_root, "D1")
    manager.refuse(turn.project_root, turn.store_root, "D1")
    with pytest.raises(Exception, match="refused by you"):
        manager.allow(turn.project_root, turn.store_root, "D1")

@pytest.mark.asyncio
async def test_a_change_wakes_the_projects_pages_with_a_newer_revision(tmp_path):
    # Plan review S1: a (re)connection first receives every kind, then each change.
    manager, turn = setup(tmp_path)
    manager.begin_turn(turn)
    current = manager.revision("p1")
    events = manager.events.subscribe("p1")
    assert "transfers" in await asyncio.wait_for(anext(events), 1)
    drop(turn, "a", url="https://a.org/x.pdf")
    manager.harvest(turn, final=True)
    assert await asyncio.wait_for(anext(events), 1) == {"transfers"}
    assert manager.revision("p1") > current
    await events.aclose()
    await manager.stop_watch(turn)

@pytest.mark.asyncio
async def test_a_late_approval_is_charged_to_its_run(tmp_path):
    manager, turn = setup(tmp_path)
    manager.begin_turn(turn); drop(turn, "a", url="https://a.org/x.pdf")
    manager.harvest(turn, final=True); await manager.stop_watch(turn)
    manager.approve(turn.project_root, turn.store_root, "D1"); await drain(manager)
    book = DownloadStore(turn.store_root).load()
    assert book.run_bytes == {"1": 3} and book.reservations == {}


@pytest.mark.asyncio
async def test_unreadable_records_warn_instead_of_failing_the_turn(tmp_path):
    manager, turn = setup(tmp_path)
    (turn.store_root / "downloads").mkdir()
    (turn.store_root / "downloads" / "requests.json").write_text("{")
    manager.begin_turn(turn)
    drop(turn, "a", url="https://a.org/x.pdf")
    await manager.stop_watch(turn)
    manager.harvest(turn, final=True)
    await manager.settle(turn)
    assert manager.turn_awaiting(turn) == []
    assert any("download records are unreadable" in w for w in manager.turn_warnings(turn))
    # The request file stays for a later look; nothing was recorded.
    assert (turn.spool / "a.json").exists()

@pytest.mark.asyncio
async def test_the_wait_pattern_matches_only_this_turns_request(tmp_path):
    # Review 2026-11-15: the old example loop ended on any downloaded record,
    # e.g. one from an earlier turn of the run with the same file name.
    import subprocess
    from app.download_rules import wait_pattern
    manager, turn = setup(tmp_path, approval="automatic")
    manager.begin_turn(turn)
    drop(turn, "d1", url="https://arxiv.org/pdf/1")
    manager.harvest(turn, final=True); await drain(manager)
    await manager.stop_watch(turn); manager.end_turn(turn)
    later = replace(turn, round_n=3, ids=[], files={}, warnings=[], unparsable={}, checks=[], watch=None,
                    policy=replace(turn.policy, approval="manual"))
    manager.begin_turn(later)
    drop(later, "d1", url="https://arxiv.org/pdf/2")
    manager.harvest(later, final=True); await drain(manager)
    path = later.temp_dir / "downloads" / "status.json"
    def matches():
        return subprocess.run(["grep", "-Eq", wait_pattern("d1.json"), str(path)]).returncode == 0
    assert [(r["id"], r["state"], r.get("request")) for r in status(later)] == [
        ("D1", "downloaded", None), ("D2", "awaiting", "d1.json")]
    assert not matches()
    manager.approve(later.project_root, later.store_root, "D2"); await drain(manager)
    assert matches()
    await manager.stop_watch(later)

@pytest.mark.asyncio
async def test_closing_ends_settle_at_once(tmp_path):
    # Review 2026-11-15: shutdown stops Auto first, and Auto waits on a turn
    # that sits in settle; settle must not hold shutdown for its 75 s.
    async def hangs(*args):
        await asyncio.sleep(3600)
    manager, turn = setup(tmp_path, approval="automatic", model_check=True, check=hangs)
    manager.begin_turn(turn); drop(turn, "a", url="https://a.org/x.pdf")
    manager.harvest(turn, final=True)
    settling = asyncio.create_task(manager.settle(turn))
    await asyncio.sleep(0.1)
    manager.close()
    await asyncio.wait_for(settling, 2)
    # A request harvested after closing (Auto's last harvest) is not waited for either.
    drop(turn, "b", url="https://a.org/y.pdf")
    manager.harvest(turn, final=True)
    await asyncio.wait_for(manager.settle(turn), 2)
    await asyncio.wait_for(manager.shutdown(), 2)
    records = DownloadStore(turn.store_root).load().requests
    assert [(r.state, r.masked) for r in records] == [("refused", True), ("refused", True)]


def settings_for(tmp_path: Path) -> Settings:
    return Settings(home=tmp_path / "home")


def chat_turn(tmp_path: Path, *, session: str, round_n: int, convert: bool = False,
              fresh: bool = True) -> DownloadTurn:
    workspace = tmp_path / "sessions" / session / "workspace"
    workspace.mkdir(parents=True, exist_ok=not fresh)
    prepare_spool(workspace, "downloads", "requests", extra_names=("status.json",))
    if convert:
        prepare_spool(workspace, "convert", "requests", extra_names=("status.json",))
    return DownloadTurn(
        project_id="p" * 32, project_root=tmp_path / "project", store_root=tmp_path / "delibra",
        temp_dir=workspace, auto_run=0, cycle=None, round_n=round_n,
        agent=session, agent_name=session[:4], session_id=session,
        policy=DownloadPolicy(enabled=True, approval="manual", convert=convert), convert=convert,
    )


def write_request(spool: Path, name: str, url: str) -> None:
    (spool / name).write_text(json.dumps({"url": url, "purpose": "test"}), encoding="utf-8")


@pytest.mark.asyncio
async def test_two_chat_turns_in_one_project_keep_their_own_status(tmp_path) -> None:
    manager = DownloadManager(settings_for(tmp_path), {})
    first = chat_turn(tmp_path, session="a" * 32, round_n=1)
    second = chat_turn(tmp_path, session="b" * 32, round_n=1)
    manager.begin_turn(first)
    manager.begin_turn(second)
    write_request(first.spool, "d1.json", "https://a.example/one.pdf")
    write_request(second.spool, "d1.json", "https://b.example/two.pdf")

    manager.harvest(first, final=True)
    manager.harvest(second, final=True)

    first_status = (first.temp_dir / "downloads" / "status.json").read_text()
    second_status = (second.temp_dir / "downloads" / "status.json").read_text()
    assert "one.pdf" in first_status and "two.pdf" not in first_status
    assert "two.pdf" in second_status and "one.pdf" not in second_status
    await manager.stop_watch(first)
    await manager.stop_watch(second)
    manager.end_turn(first)
    manager.end_turn(second)


class PdfFetcher:
    async def fetch(self, url, *, check_first, project_root, folder, filename, request_id, budget, on_type=None, expected=None):
        target = project_root / folder / "paper.pdf"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"%PDF-1.7 x")
        return FetchResult(url, f"{folder}/paper.pdf", "ab" * 32, 10, "pdf")


def pdf_fetcher() -> PdfFetcher:
    return PdfFetcher()


async def download_one(manager: DownloadManager, tmp_path: Path, *, convert: bool):
    (tmp_path / "project").mkdir(exist_ok=True)
    turn = chat_turn(tmp_path, session="c" * 32, round_n=1)
    turn.policy = DownloadPolicy(enabled=True, folder="raw", approval="automatic", convert=convert)
    manager.begin_turn(turn)
    write_request(turn.spool, "d1.json", "https://a.example/paper.pdf")
    manager.harvest(turn, final=True)
    await manager.idle()
    await manager.stop_watch(turn)
    manager.end_turn(turn)
    return DownloadStore(tmp_path / "delibra").get("D1")


@pytest.mark.asyncio
async def test_a_downloaded_pdf_is_converted_beside_itself(tmp_path) -> None:
    calls = []

    async def fake_convert(staged, **kwargs):
        calls.append(kwargs["display_path"])
        return ConvertResult("converted", None, b"# converted\n", "pdf")

    manager = DownloadManager(settings_for(tmp_path), {}, fetcher=pdf_fetcher(), converter=fake_convert)
    record = await download_one(manager, tmp_path, convert=True)

    assert calls == [record.path]
    saved = DownloadStore(tmp_path / "delibra").get(record.id)
    assert (saved.convert_state, saved.converted_path) == ("converted", f"{record.path}.md")
    assert (tmp_path / "project" / f"{record.path}.md").read_bytes() == b"# converted\n"
    index = (tmp_path / "project" / "raw" / "index.md").read_text()
    assert f"{record.path}.md" in index


@pytest.mark.asyncio
async def test_a_conversion_gets_the_saved_longest_conversion(tmp_path) -> None:
    """U3 A1.5: the Settings value caps the PDF step; read per conversion, no restart."""
    from app.config import save_longest_conversion_minutes

    limits = []

    async def fake_convert(staged, **kwargs):
        limits.append(kwargs["max_seconds"])
        return ConvertResult("converted", None, b"# converted\n", "pdf")

    settings = settings_for(tmp_path)
    settings.home.mkdir(parents=True)
    save_longest_conversion_minutes(settings.home, 45)
    manager = DownloadManager(settings, {}, fetcher=pdf_fetcher(), converter=fake_convert)
    await download_one(manager, tmp_path, convert=True)
    assert limits == [45 * 60]


@pytest.mark.asyncio
async def test_a_conversion_gets_the_saved_memory_cap(tmp_path) -> None:
    """U3 A2.2 (M4): config.json's cap, read per conversion like the time limit."""
    from app.config import write_config_file

    limits = []

    async def fake_convert(staged, **kwargs):
        limits.append(kwargs["memory_limit"])
        return ConvertResult("converted", None, b"# converted\n", "pdf")

    settings = settings_for(tmp_path)
    settings.home.mkdir(parents=True)
    write_config_file(settings.home, {"converter_memory_limit_gib": 6})
    manager = DownloadManager(settings, {}, fetcher=pdf_fetcher(), converter=fake_convert)
    await download_one(manager, tmp_path, convert=True)
    assert limits == [6 * 1024**3]


@pytest.mark.asyncio
async def test_a_conversion_gets_the_saved_device(tmp_path) -> None:
    """U3 A2.3 (M2): Settings' device, read per conversion."""
    from app.config import save_converter_device

    devices = []

    async def fake_convert(staged, **kwargs):
        devices.append(kwargs["device"])
        return ConvertResult("converted", None, b"# converted\n", "pdf")

    settings = settings_for(tmp_path)
    settings.home.mkdir(parents=True)
    save_converter_device(settings.home, "gpu")
    manager = DownloadManager(settings, {}, fetcher=pdf_fetcher(), converter=fake_convert)
    await download_one(manager, tmp_path, convert=True)
    assert devices == ["gpu"]


@pytest.mark.asyncio
async def test_a_failed_conversion_keeps_the_download(tmp_path) -> None:
    async def failing(staged, **kwargs):
        return ConvertResult("failed", "converter exited with 3")

    manager = DownloadManager(settings_for(tmp_path), {}, fetcher=pdf_fetcher(), converter=failing)
    record = await download_one(manager, tmp_path, convert=True)

    saved = DownloadStore(tmp_path / "delibra").get(record.id)
    assert saved.state == "downloaded"
    assert (saved.convert_state, saved.convert_reason) == ("failed", "converter exited with 3")


@pytest.mark.asyncio
async def test_an_unsupported_download_is_skipped_with_magikas_label(tmp_path) -> None:
    async def unsupported(staged, **kwargs):
        return ConvertResult("unsupported", "not a supported document (Magika: html)", kind="html")

    manager = DownloadManager(settings_for(tmp_path), {}, fetcher=pdf_fetcher(), converter=unsupported)
    record = await download_one(manager, tmp_path, convert=True)

    saved = DownloadStore(tmp_path / "delibra").get(record.id)
    assert (saved.convert_state, saved.convert_reason) == (
        "skipped", "not a supported document (Magika: html)"
    )


@pytest.mark.asyncio
async def test_conversion_off_leaves_downloads_alone(tmp_path) -> None:
    async def never(*args, **kwargs):
        raise AssertionError("must not convert")

    manager = DownloadManager(settings_for(tmp_path), {}, fetcher=pdf_fetcher(), converter=never)
    record = await download_one(manager, tmp_path, convert=False)
    assert DownloadStore(tmp_path / "delibra").get(record.id).convert_state is None


@pytest.mark.asyncio
async def test_a_convert_request_converts_once_and_reuses_unchanged_files(tmp_path) -> None:
    calls = []

    async def fake_convert(staged, **kwargs):
        calls.append(kwargs["display_path"])
        return ConvertResult("converted", None, b"# md\n", "pdf")

    project = tmp_path / "project"
    (project / "docs").mkdir(parents=True)
    (project / "docs" / "a.pdf").write_bytes(b"%PDF-1.7 a")
    manager = DownloadManager(settings_for(tmp_path), {}, converter=fake_convert)
    for round_n in (1, 2):
        turn = chat_turn(tmp_path, session="a" * 32, round_n=round_n, convert=True, fresh=round_n == 1)
        manager.begin_turn(turn)
        (turn.convert_spool / "c1.json").write_text('{"path": "docs/a.pdf"}')
        manager.harvest(turn, final=True)
        await manager.idle()
        await manager.stop_watch(turn)
        manager.end_turn(turn)

    assert calls == ["docs/a.pdf"]
    assert (project / "docs/source/raw/converted/docs/a.pdf.md").read_bytes() == b"# md\n"
    status = (turn.temp_dir / "convert" / "status.json").read_text()
    assert '"state": "converted"' in status and '"reason": "reused"' in status


@pytest.mark.asyncio
@pytest.mark.parametrize("first_reason, reused_reason", [
    ("structure lost; converted with pypdf (Docling: memory use over 4 GiB (converter memory cap))",
     "reused; structure lost; converted with pypdf (Docling: memory use over 4 GiB (converter memory cap))"),
    ("no text found; the file may be scanned images", "reused; no text found; the file may be scanned images"),
    (None, "reused"),
])
async def test_a_reused_conversion_keeps_the_first_ones_warning(tmp_path, first_reason, reused_reason) -> None:
    """U3 A2.2 (Codex review #5): the warning lives only in the record's reason; a second
    request for the same file must not turn "structure lost" into a plain "reused"."""
    calls = []

    async def fake_convert(staged, **kwargs):
        calls.append(kwargs["display_path"])
        return ConvertResult("converted", first_reason, b"# md\n", "pdf")

    project = tmp_path / "project"
    (project / "docs").mkdir(parents=True)
    (project / "docs" / "a.pdf").write_bytes(b"%PDF-1.7 a")
    manager = DownloadManager(settings_for(tmp_path), {}, converter=fake_convert)
    for round_n in (1, 2, 3):  # the third reuses the second's record: no "reused; reused"
        turn = chat_turn(tmp_path, session="a" * 32, round_n=round_n, convert=True, fresh=round_n == 1)
        manager.begin_turn(turn)
        (turn.convert_spool / "c1.json").write_text('{"path": "docs/a.pdf"}')
        manager.harvest(turn, final=True)
        await manager.idle()
        await manager.stop_watch(turn)
        manager.end_turn(turn)

    assert calls == ["docs/a.pdf"]  # reuse itself stays (the downloads design's SHA rule)
    status = (turn.temp_dir / "convert" / "status.json").read_text()
    assert json.dumps(reused_reason) in status and "reused; reused" not in status


@pytest.mark.asyncio
@pytest.mark.parametrize("path, reason", [
    ("../x.pdf", "not a convertible project file"),
    (".delibra/x.pdf", "not a convertible project file"),
    ("notes.txt", "not a supported document"),
    ("link.pdf", "not a convertible project file"),
])
async def test_bad_convert_requests_are_refused_with_reasons(tmp_path, path, reason) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / "notes.txt").write_text("hello")
    (project / "real.pdf").write_bytes(b"%PDF-1.7")
    (project / "link.pdf").symlink_to(project / "real.pdf")

    async def unsupported(staged, **kwargs):  # what Magika says about notes.txt
        return ConvertResult("unsupported", "not a supported document (Magika: txt)", kind="txt")

    manager = DownloadManager(settings_for(tmp_path), {}, converter=unsupported)
    turn = chat_turn(tmp_path, session="b" * 32, round_n=1, convert=True)
    manager.begin_turn(turn)
    (turn.convert_spool / "c1.json").write_text(json.dumps({"path": path}))
    manager.harvest(turn, final=True)
    await manager.idle()

    status = (turn.temp_dir / "convert" / "status.json").read_text()
    assert '"state": "refused"' in status
    assert reason in status
    await manager.stop_watch(turn)
    manager.end_turn(turn)


@pytest.mark.asyncio
async def test_a_conversions_only_turn_reads_no_download_requests(tmp_path) -> None:
    async def fake_convert(staged, **kwargs):
        return ConvertResult("converted", None, b"# md\n", "pdf")

    project = tmp_path / "project"
    project.mkdir()
    (project / "a.pdf").write_bytes(b"%PDF-1.7 a")
    manager = DownloadManager(settings_for(tmp_path), {}, converter=fake_convert)
    turn = chat_turn(tmp_path, session="d" * 32, round_n=1, convert=True)
    turn.policy = DownloadPolicy(enabled=False, convert=True)
    import shutil
    shutil.rmtree(turn.temp_dir / "downloads")  # a convert-only turn has no download spool
    manager.begin_turn(turn)
    (turn.convert_spool / "c1.json").write_text('{"path": "a.pdf"}')
    for _ in range(100):  # the watcher picks it up live
        if (project / "docs/source/raw/converted/a.pdf.md").exists():
            break
        await asyncio.sleep(0.02)
    manager.harvest(turn, final=True)
    await manager.idle()
    await manager.stop_watch(turn)
    manager.end_turn(turn)

    assert DownloadStore(tmp_path / "delibra").load().requests == []
    assert not (turn.temp_dir / "downloads").exists()
    assert '"state": "converted"' in (turn.temp_dir / "convert" / "status.json").read_text()
    assert turn.warnings == []


@pytest.mark.asyncio
async def test_a_late_conversion_does_not_overwrite_the_next_turns_status(tmp_path) -> None:
    release = asyncio.Event()

    async def slow_convert(staged, **kwargs):
        await release.wait()
        return ConvertResult("converted", None, b"# md\n", "pdf")

    project = tmp_path / "project"
    project.mkdir()
    (project / "a.pdf").write_bytes(b"%PDF-1.7 a")
    manager = DownloadManager(settings_for(tmp_path), {}, converter=slow_convert)
    first = chat_turn(tmp_path, session="e" * 32, round_n=1, convert=True)
    manager.begin_turn(first)
    (first.convert_spool / "c1.json").write_text('{"path": "a.pdf"}')
    manager.harvest(first, final=True)
    await manager.stop_watch(first)
    manager.end_turn(first)

    second = chat_turn(tmp_path, session="e" * 32, round_n=2, convert=True, fresh=False)
    manager.begin_turn(second)
    (second.convert_spool / "c1.json").write_text('{"path": "../x.pdf"}')  # refused at once
    manager.harvest(second, final=False)
    await manager.stop_watch(second)  # no watcher rewrite: the late result's own write counts
    release.set()
    await manager.idle()

    lines = (second.temp_dir / "convert" / "status.json").read_text().splitlines()
    assert any('"id": "C2", "request": "c1.json"' in line and '"refused"' in line for line in lines)
    assert any('"id": "C1"' in line and '"request"' not in line and '"converted"' in line for line in lines)
    manager.end_turn(second)


@pytest.mark.asyncio
async def test_only_one_conversion_runs_at_a_time(tmp_path) -> None:
    active, peak = 0, 0

    async def counting(staged, **kwargs):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.05)
        active -= 1
        return ConvertResult("converted", None, b"# md\n", "pdf")

    project = tmp_path / "project"
    project.mkdir()
    for name in ("a", "b", "c"):
        (project / f"{name}.pdf").write_bytes(b"%PDF-1.7 " + name.encode())
    manager = DownloadManager(settings_for(tmp_path), {}, fetcher=pdf_fetcher(), converter=counting)
    turn = chat_turn(tmp_path, session="f" * 32, round_n=1, convert=True)
    turn.policy = DownloadPolicy(enabled=True, folder="raw", approval="automatic", convert=True)
    manager.begin_turn(turn)
    write_request(turn.spool, "d1.json", "https://a.example/paper.pdf")
    for name in ("a", "b", "c"):
        (turn.convert_spool / f"{name}.json").write_text(json.dumps({"path": f"{name}.pdf"}))
    manager.harvest(turn, final=True)
    await manager.idle()
    await manager.stop_watch(turn)
    manager.end_turn(turn)
    assert peak == 1


@pytest.mark.asyncio
async def test_a_harvest_after_shutdown_records_but_starts_nothing(tmp_path) -> None:
    from app.convert_store import ConversionStore

    async def never(*args, **kwargs):
        raise AssertionError("no conversion may start after shutdown")

    (tmp_path / "project").mkdir()
    (tmp_path / "project" / "a.pdf").write_bytes(b"%PDF-1.7")
    manager = DownloadManager(settings_for(tmp_path), {}, fetcher=pdf_fetcher(), converter=never)
    turn = chat_turn(tmp_path, session="9" * 32, round_n=1, convert=True)
    turn.policy = DownloadPolicy(enabled=True, folder="raw", approval="automatic", convert=True)
    manager.begin_turn(turn)
    await manager.stop_watch(turn)
    await manager.shutdown()
    write_request(turn.spool, "d1.json", "https://a.example/paper.pdf")
    (turn.convert_spool / "c1.json").write_text('{"path": "a.pdf"}')

    manager.harvest(turn, final=True)  # a chat reply finalised after the server's last shutdown step

    assert manager._tasks == set()
    manager.recover(turn.store_root)
    assert DownloadStore(turn.store_root).get("D1").state == "failed"
    assert [r.state for r in ConversionStore(turn.store_root).load()] == ["failed"]


@pytest.mark.parametrize("agent, code_execution, shell", [
    ("claude", False, False), ("codex", False, True), ("claude", True, True), ("codex", True, True),
])
def test_turn_notes_follow_the_one_shell_rule(tmp_path, agent, code_execution, shell) -> None:
    from app.download_manager import turn_spool_notes

    workspace = tmp_path / agent / str(code_execution)
    workspace.mkdir(parents=True)
    notes = "".join(turn_spool_notes(workspace, DownloadPolicy(enabled=True, convert=True), agent=agent, code_execution=code_execution))
    assert ("until grep" in notes) is shell
    assert f"{(workspace / 'downloads' / 'requests').as_posix()}/" in notes
    assert f"{(workspace / 'convert' / 'requests').as_posix()}/ named like c1.json" in notes
    assert (workspace / "convert" / "requests").is_dir()


@pytest.mark.asyncio
async def test_idle_returns_when_a_finished_task_is_not_yet_discarded(tmp_path, monkeypatch):
    # Python 3.12's gather completes at once, without yielding, when every task
    # is already done. A task that finished but whose discard callback is still
    # queued then kept idle() spinning forever at 100% CPU (seen in the suite).
    manager = DownloadManager(settings_for(tmp_path), {})

    async def nothing():
        return None

    task = asyncio.create_task(nothing())
    manager._tasks.add(task)
    task.add_done_callback(manager._tasks.discard)
    await asyncio.sleep(0)  # the task finishes; its discard callback is only queued
    assert task.done() and task in manager._tasks

    real_gather, calls = asyncio.gather, []

    def bounded_gather(*args, **kwargs):
        calls.append(1)
        if len(calls) > 50:  # fail instead of hanging the suite
            raise AssertionError("idle() never let the finished task be discarded")
        return real_gather(*args, **kwargs)

    monkeypatch.setattr(asyncio, "gather", bounded_gather)
    await manager.idle()
    assert not manager._tasks


class GatedConverter:
    """Converts once `release` is set; records each call and tells when one started."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.release = asyncio.Event()
        self.started = asyncio.Event()

    async def __call__(self, staged, **kwargs):
        self.calls.append(kwargs["display_path"])
        self.started.set()
        await self.release.wait()
        return ConvertResult("converted", None, b"# md\n", "pdf")


def convert_project(tmp_path: Path, *names: str) -> Path:
    project = tmp_path / "project"
    project.mkdir(exist_ok=True)
    for name in names:
        (project / name).write_bytes(b"%PDF-1.7 " + name.encode())
    return project


def request_conversions(turn: DownloadTurn, *names: str) -> None:
    for index, name in enumerate(names, start=1):
        (turn.convert_spool / f"c{index}.json").write_text(json.dumps({"path": name}))


def convert_status(turn: DownloadTurn) -> dict[str, dict]:
    lines = (turn.temp_dir / "convert" / "status.json").read_text()
    return {item["id"]: item for item in json.loads(lines)["requests"]}


async def until(condition, timeout: float = 10.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not condition():
        assert loop.time() < deadline, "condition not reached"
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_a_conversion_is_queued_until_it_holds_the_slot(tmp_path) -> None:
    from app.convert_store import ConversionStore

    convert_project(tmp_path, "a.pdf", "b.pdf")
    converter = GatedConverter()
    manager = DownloadManager(settings_for(tmp_path), {}, converter=converter)
    turn = chat_turn(tmp_path, session="g" * 32, round_n=1, convert=True)
    manager.begin_turn(turn)
    request_conversions(turn, "a.pdf", "b.pdf")
    manager.harvest(turn, final=True)
    await converter.started.wait()

    states = {r.id: r.state for r in ConversionStore(turn.store_root).load()}
    assert states == {"C1": "converting", "C2": "queued"}
    assert convert_status(turn)["C2"]["state"] == "queued"
    view = manager.conversion_jobs(turn.store_root)
    assert view["C1"].position is None and view["C1"].started_at is not None
    assert view["C2"].position == 1

    converter.release.set()
    await manager.idle()
    assert {r.state for r in ConversionStore(turn.store_root).load()} == {"converted"}
    assert manager.conversion_jobs(turn.store_root) == {}
    await manager.stop_watch(turn)
    manager.end_turn(turn)


@pytest.mark.asyncio
async def test_a_download_waits_queued_behind_a_running_conversion(tmp_path) -> None:
    convert_project(tmp_path, "a.pdf")
    converter = GatedConverter()
    manager = DownloadManager(settings_for(tmp_path), {}, fetcher=pdf_fetcher(), converter=converter)
    turn = chat_turn(tmp_path, session="h" * 32, round_n=1, convert=True)
    turn.policy = DownloadPolicy(enabled=True, folder="raw", approval="automatic", convert=True)
    manager.begin_turn(turn)
    request_conversions(turn, "a.pdf")
    manager.harvest(turn, final=True)
    await converter.started.wait()
    write_request(turn.spool, "d1.json", "https://a.example/paper.pdf")
    manager.harvest(turn, final=True)
    store = DownloadStore(turn.store_root)
    await until(lambda: store.get("D1").convert_state is not None)

    assert (store.get("D1").state, store.get("D1").convert_state) == ("downloaded", "queued")
    assert manager.conversion_jobs(turn.store_root)["D1"].position == 1

    converter.release.set()
    await manager.idle()
    assert store.get("D1").convert_state == "converted"
    await manager.stop_watch(turn)
    manager.end_turn(turn)


@pytest.mark.asyncio
async def test_cancelling_a_queued_request_never_converts_it(tmp_path) -> None:
    from app.convert_store import ConversionStore

    convert_project(tmp_path, "a.pdf", "b.pdf")
    converter = GatedConverter()
    manager = DownloadManager(settings_for(tmp_path), {}, converter=converter)
    turn = chat_turn(tmp_path, session="i" * 32, round_n=1, convert=True)
    manager.begin_turn(turn)
    request_conversions(turn, "a.pdf", "b.pdf")
    manager.harvest(turn, final=True)
    await converter.started.wait()

    await manager.cancel_conversion(turn.store_root, "C2")

    record = {r.id: r for r in ConversionStore(turn.store_root).load()}["C2"]
    assert (record.state, record.reason) == ("cancelled", "cancelled by the user")
    assert convert_status(turn)["C2"]["state"] == "cancelled"
    assert convert_status(turn)["C2"]["reason"] == "cancelled by the user"
    converter.release.set()
    await manager.idle()
    assert converter.calls == ["a.pdf"]
    await manager.stop_watch(turn)
    manager.end_turn(turn)


@pytest.mark.asyncio
async def test_a_request_cancelled_before_its_task_ran_is_cancelled(tmp_path) -> None:
    from app.convert_store import ConversionStore

    convert_project(tmp_path, "a.pdf")
    converter = GatedConverter()
    manager = DownloadManager(settings_for(tmp_path), {}, converter=converter)
    turn = chat_turn(tmp_path, session="j" * 32, round_n=1, convert=True)
    manager.begin_turn(turn)
    request_conversions(turn, "a.pdf")
    manager.harvest(turn, final=True)  # its task has not run a single step yet

    await manager.cancel_conversion(turn.store_root, "C1")

    assert [r.state for r in ConversionStore(turn.store_root).load()] == ["cancelled"]
    await manager.idle()
    assert converter.calls == []
    await manager.stop_watch(turn)
    manager.end_turn(turn)


@pytest.mark.asyncio
async def test_cancelling_a_download_conversion_keeps_the_download(tmp_path) -> None:
    converter = GatedConverter()
    manager = DownloadManager(settings_for(tmp_path), {}, fetcher=pdf_fetcher(), converter=converter)
    (tmp_path / "project").mkdir()
    turn = chat_turn(tmp_path, session="k" * 32, round_n=1)
    turn.policy = DownloadPolicy(enabled=True, folder="raw", approval="automatic", convert=True)
    manager.begin_turn(turn)
    write_request(turn.spool, "d1.json", "https://a.example/paper.pdf")
    manager.harvest(turn, final=True)
    await converter.started.wait()
    store = DownloadStore(turn.store_root)
    assert store.get("D1").convert_state == "converting"

    await manager.cancel_conversion(turn.store_root, "D1")

    saved = store.get("D1")
    assert (saved.state, saved.convert_state, saved.convert_reason) == (
        "downloaded", "cancelled", "cancelled by the user"
    )
    assert status(turn)[0]["convert_state"] == "cancelled"
    await manager.idle()
    await manager.stop_watch(turn)
    manager.end_turn(turn)


@pytest.mark.asyncio
async def test_a_finished_or_unknown_conversion_cannot_be_cancelled(tmp_path) -> None:
    from app.storage import StorageError

    convert_project(tmp_path, "a.pdf")
    converter = GatedConverter()
    converter.release.set()
    manager = DownloadManager(settings_for(tmp_path), {}, converter=converter)
    turn = chat_turn(tmp_path, session="l" * 32, round_n=1, convert=True)
    manager.begin_turn(turn)
    request_conversions(turn, "a.pdf")
    manager.harvest(turn, final=True)
    await manager.idle()

    with pytest.raises(StorageError, match="C1 has nothing to cancel: it is converted"):
        await manager.cancel_conversion(turn.store_root, "C1")
    with pytest.raises(StorageError, match="C9 has nothing to cancel"):
        await manager.cancel_conversion(turn.store_root, "C9")
    await manager.stop_watch(turn)
    manager.end_turn(turn)


@pytest.mark.asyncio
async def test_a_shutdown_leaves_queued_conversions_to_restart_recovery(tmp_path) -> None:
    from app.convert_store import ConversionStore

    convert_project(tmp_path, "a.pdf", "b.pdf")
    converter = GatedConverter()
    manager = DownloadManager(settings_for(tmp_path), {}, converter=converter)
    turn = chat_turn(tmp_path, session="m" * 32, round_n=1, convert=True)
    manager.begin_turn(turn)
    request_conversions(turn, "a.pdf", "b.pdf")
    manager.harvest(turn, final=True)
    await converter.started.wait()
    await manager.stop_watch(turn)

    await manager.shutdown()

    conversions = ConversionStore(turn.store_root)
    assert [r.state for r in conversions.load()] == ["converting", "queued"]
    manager.recover(turn.store_root)
    assert {(r.state, r.reason) for r in conversions.load()} == {("failed", "interrupted by restart")}


@MAC
@pytest.mark.asyncio
async def test_cancelling_a_running_conversion_kills_its_worker(tmp_path) -> None:
    import os
    from functools import partial
    from app.convert_store import ConversionStore
    from app.doc_convert import convert_file

    worker = tmp_path / "stub_worker" / "worker.py"
    worker.parent.mkdir()
    worker.write_text(
        "import json, os, pathlib, sys, time\n"
        "source, output, kind = sys.argv[1], sys.argv[2], sys.argv[3]\n"
        "if kind == 'identify':\n"
        "    open(output, 'w').write(json.dumps({'label': 'pdf', 'score': 0.99, 'pages': 2, 'is_text': False}))\n"
        "    raise SystemExit(0)\n"
        "out = pathlib.Path(output)\n"
        "out.with_name('pid.tmp').write_text(str(os.getpid()))\n"
        "out.with_name('pid.tmp').rename(out.with_name('pid'))\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    convert_project(tmp_path, "a.pdf")
    manager = DownloadManager(settings_for(tmp_path), {}, converter=partial(convert_file, worker=worker))
    turn = chat_turn(tmp_path, session="n" * 32, round_n=1, convert=True)
    manager.begin_turn(turn)
    request_conversions(turn, "a.pdf")
    manager.harvest(turn, final=True)
    scratch = turn.store_root / "downloads" / ".converting"
    await until(lambda: any(scratch.glob("convert-*/pid")))
    pid = int(next(scratch.glob("convert-*/pid")).read_text())
    assert manager.conversion_jobs(turn.store_root)["C1"].limit == 60 + 300  # no models: pypdf only

    await manager.cancel_conversion(turn.store_root, "C1")

    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    assert [(r.state, r.reason) for r in ConversionStore(turn.store_root).load()] == [
        ("cancelled", "cancelled by the user")
    ]
    assert list(scratch.iterdir()) == []
    await manager.idle()
    await manager.stop_watch(turn)
    manager.end_turn(turn)


@pytest.mark.asyncio
async def test_a_convert_request_with_a_lone_surrogate_is_refused_at_the_spool(tmp_path) -> None:
    from app.convert_store import ConversionStore

    convert_project(tmp_path, "a.pdf")
    manager = DownloadManager(settings_for(tmp_path), {}, converter=GatedConverter())
    turn = chat_turn(tmp_path, session="o" * 32, round_n=1, convert=True)
    manager.begin_turn(turn)
    (turn.convert_spool / "c1.json").write_bytes(b'{"path": "x\\ud800.pdf"}')
    manager.harvest(turn, final=True)
    await manager.idle()

    assert ConversionStore(turn.store_root).load() == []
    assert convert_status(turn) == {}
    assert manager.turn_warnings(turn) == ["convert request c1.json refused: path must be valid text"]
    await manager.stop_watch(turn)
    manager.end_turn(turn)


@pytest.mark.asyncio
async def test_an_unexpected_error_fails_a_requested_conversion_and_says_so(tmp_path, monkeypatch) -> None:
    from app.convert_store import ConversionStore

    async def broken(*args, **kwargs):
        raise RuntimeError("boom /private/path")

    monkeypatch.setattr("app.download_manager._stage", broken)
    convert_project(tmp_path, "a.pdf")
    manager = DownloadManager(settings_for(tmp_path), {}, converter=GatedConverter())
    turn = chat_turn(tmp_path, session="p" * 32, round_n=1, convert=True)
    manager.begin_turn(turn)
    request_conversions(turn, "a.pdf")
    manager.harvest(turn, final=True)
    await manager.idle()

    assert [(r.state, r.reason) for r in ConversionStore(turn.store_root).load()] == [("failed", "unexpected error")]
    assert (convert_status(turn)["C1"]["state"], convert_status(turn)["C1"]["reason"]) == ("failed", "unexpected error")
    assert manager.conversion_jobs(turn.store_root) == {}
    await manager.stop_watch(turn)
    manager.end_turn(turn)


@pytest.mark.asyncio
async def test_an_unexpected_error_fails_a_download_conversion_and_keeps_the_download(tmp_path, monkeypatch) -> None:
    async def broken(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("app.download_manager._stage", broken)
    manager = DownloadManager(settings_for(tmp_path), {}, fetcher=pdf_fetcher(), converter=GatedConverter())
    record = await download_one(manager, tmp_path, convert=True)

    saved = DownloadStore(tmp_path / "delibra").get(record.id)
    assert (saved.state, saved.convert_state, saved.convert_reason) == ("downloaded", "failed", "unexpected error")


@pytest.mark.asyncio
async def test_a_cancelled_download_conversion_can_be_retried(tmp_path) -> None:
    from app.storage import StorageError

    converter = GatedConverter()
    manager = DownloadManager(settings_for(tmp_path), {}, fetcher=pdf_fetcher(), converter=converter)
    (tmp_path / "project").mkdir()
    turn = chat_turn(tmp_path, session="q" * 32, round_n=1)
    turn.policy = DownloadPolicy(enabled=True, folder="raw", approval="automatic", convert=True)
    manager.begin_turn(turn)
    write_request(turn.spool, "d1.json", "https://a.example/paper.pdf")
    manager.harvest(turn, final=True)
    await converter.started.wait()
    await manager.cancel_conversion(turn.store_root, "D1")
    store = DownloadStore(turn.store_root)

    record = manager.retry_conversion(turn.project_root, turn.store_root, "D1")

    assert (record.convert_state, record.convert_reason) == ("queued", None)
    assert manager.conversion_jobs(turn.store_root)["D1"].position == 1
    converter.release.set()
    await manager.idle()
    assert (store.get("D1").convert_state, store.get("D1").converted_path) == ("converted", "raw/paper.pdf.md")
    with pytest.raises(StorageError, match="D1 has no cancelled or failed conversion to retry"):
        manager.retry_conversion(turn.project_root, turn.store_root, "D1")
    await manager.stop_watch(turn)
    manager.end_turn(turn)


@pytest.mark.asyncio
async def test_a_cancelled_requested_file_can_simply_be_requested_again(tmp_path) -> None:
    from app.convert_store import ConversionStore

    convert_project(tmp_path, "a.pdf")
    converter = GatedConverter()
    manager = DownloadManager(settings_for(tmp_path), {}, converter=converter)
    turn = chat_turn(tmp_path, session="r" * 32, round_n=1, convert=True)
    manager.begin_turn(turn)
    request_conversions(turn, "a.pdf")
    manager.harvest(turn, final=True)
    await converter.started.wait()
    await manager.cancel_conversion(turn.store_root, "C1")
    converter.release.set()
    (turn.convert_spool / "again.json").write_text(json.dumps({"path": "a.pdf"}))
    manager.harvest(turn, final=True)
    await manager.idle()

    assert [(r.id, r.state) for r in ConversionStore(turn.store_root).load()] == [
        ("C1", "cancelled"), ("C2", "converted")
    ]
    await manager.stop_watch(turn)
    manager.end_turn(turn)


# --- Ubuntu U1: the download-check CLI runs outside the runner, so it needs the admission too ---

def _admission(monkeypatch, system, answer):
    seen = []
    async def admission(provider, version, **_kw):
        seen.append((provider, version))
        return answer
    async def probe(provider, executable):
        return f"{executable} 2.1.322"
    monkeypatch.setattr("app.platform_support.current_system", lambda: system)
    monkeypatch.setattr("app.platform_support.linux_research_admission", admission)
    monkeypatch.setattr("app.download_manager.probe_build_version", probe)
    monkeypatch.setattr("app.download_manager.BATCH_WINDOW_SECONDS", 0)
    return seen

@pytest.mark.asyncio
@pytest.mark.parametrize("system, answer, reason", [
    ("linux", "Claude is not qualified on this system: no evidence for Ubuntu 24.04 on aarch64",
     "model check unavailable: Claude is not qualified on this system: no evidence for Ubuntu 24.04 on aarch64"),
    ("linux", None, "flagged by model check"),
    ("darwin", "never consulted", "flagged by model check"),
])
async def test_the_download_check_cli_runs_only_where_its_provider_is_admitted(tmp_path, monkeypatch, system, answer, reason):
    seen = _admission(monkeypatch, system, answer)
    calls = []
    async def check(provider, executable, model, items, work_root, prompts=None):
        calls.append(provider)
        return {rid: ("flag", "looks encoded") for rid, _ in items}
    manager, turn = setup(tmp_path, approval="automatic", model_check=True, check=check)
    manager.begin_turn(turn); drop(turn, "a", url="https://a.org/x.pdf")
    manager.harvest(turn, final=True); await manager.settle(turn); await drain(manager)
    assert status(turn)[0]["reason"] == reason
    assert seen == ([] if system == "darwin" else [("claude", "claude 2.1.322")])
    assert calls == ([] if answer is not None and system == "linux" else ["claude"])


@pytest.mark.asyncio
async def test_a_conversion_runs_with_the_newest_selected_pack(tmp_path, monkeypatch):
    from app import converter_env as ce
    calls = []

    async def fake_convert(staged, **kwargs):
        calls.append(kwargs["python"])
        return ConvertResult("converted", None, b"# converted\n", "pdf")

    for name in ("pack", "pack2"):
        state = ce.PackState(ce.Selected(f"/{name}/bin/python", None, "checkout"), None)
        monkeypatch.setattr(ce, "refresh", lambda home: state)
        root = tmp_path / name
        root.mkdir()
        manager = DownloadManager(settings_for(root), {}, fetcher=pdf_fetcher(), converter=fake_convert)
        await download_one(manager, root, convert=True)
    assert calls == ["/pack/bin/python", "/pack2/bin/python"]


@pytest.mark.asyncio
async def test_codex_model_check_still_requires_bwrap(tmp_path, monkeypatch, blocked_codex) -> None:
    async def probe(provider, executable):
        return "codex-cli 0.175.0"

    async def never(*args, **kwargs):
        pytest.fail("The model check should have been refused")

    blocked_codex.configure_sandbox_off(("codex",), False)
    monkeypatch.setattr("app.download_manager.probe_build_version", probe)
    monkeypatch.setattr("app.download_manager.BATCH_WINDOW_SECONDS", 0)
    manager, turn = setup(tmp_path, approval="automatic", model_check=True, check=never)
    turn.policy = replace(turn.policy, check_provider="codex")
    manager.begin_turn(turn)
    drop(turn, "a", url="https://a.org/x.pdf")
    manager.harvest(turn, final=True)
    await manager.settle(turn)
    await drain(manager)
    reason = status(turn)[0]["reason"]
    assert reason.startswith("model check unavailable: ") and blocked_codex.BWRAP_BLOCKED in reason
    await manager.stop_watch(turn)


@pytest.mark.asyncio
async def test_queued_job_leases_formats_at_start(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager
    from app import converter_env as ce
    from app.doc_convert import ConvertResult

    selected = ce.Selected("first", None, "home", ("pdf",))
    held, calls = [], []
    release = asyncio.Event()

    @asynccontextmanager
    async def lease(home):
        held.append(selected)
        try:
            yield selected
        finally:
            held.pop()

    async def convert(staged, **kw):
        assert kw["models_dir"] is None
        calls.append((kw["python"], kw["formats"]))
        await release.wait()
        assert calls[-1] == (held[-1].python, held[-1].formats)
        return ConvertResult("converted", None, b"out", "pdf")

    monkeypatch.setattr(ce, "use", lease)
    convert_project(tmp_path, "a.pdf", "b.pdf")
    manager = DownloadManager(settings_for(tmp_path), {}, converter=convert)
    turn = chat_turn(tmp_path, session="g" * 32, round_n=1, convert=True)
    manager.begin_turn(turn)
    request_conversions(turn, "a.pdf", "b.pdf")
    manager.harvest(turn, final=True)
    await until(lambda: bool(calls))
    selected = ce.Selected("next", None, "home", ("pdf", "excel"))
    release.set()
    await manager.idle()
    assert calls == [("first", ("pdf",)), ("next", ("pdf", "excel"))]
    assert not held
    await manager.stop_watch(turn)
    manager.end_turn(turn)

@pytest.mark.asyncio
async def test_manual_file_needs_no_live_chat(tmp_path):
    from app.convert_store import ConversionStore
    from app.doc_convert import ConvertResult
    manager, turn = setup(tmp_path)
    src = turn.project_root / "report.pdf"
    src.write_bytes(b"%PDF-1.7 synthetic file")
    async def fake(staged, **kwargs):
        assert staged.read_bytes() == src.read_bytes()
        return ConvertResult("converted", None, b"Sample report", "pdf")
    manager.converter = fake
    row = manager.convert_manual(turn.project_root, turn.store_root,
                                 turn.project_id, "raw", "report.pdf")
    await drain(manager)
    saved = next(r for r in ConversionStore(turn.store_root).load() if r.id == row.id)
    assert saved.manual and saved.state == "converted"
    assert (turn.project_root / saved.output).read_bytes() == b"Sample report"
    assert not manager._turns and not manager._turn_owns(turn, saved)


@pytest.mark.asyncio
async def test_manual_schedule_failure_and_reverted_source(tmp_path, monkeypatch):
    from app.convert_store import ConversionStore
    from app.doc_convert import ConvertResult
    from app.storage import StorageError
    manager, turn = setup(tmp_path)
    source = turn.project_root / "report.pdf"
    records = ConversionStore(turn.store_root)
    args = turn.project_root, turn.store_root, turn.project_id, "raw", source.name

    async def fake(staged, **kwargs):
        return ConvertResult("converted", None, staged.read_bytes(), "pdf")

    manager.converter = fake
    for data in (b"first", b"second", b"first"):
        source.write_bytes(data)
        manager.convert_manual(*args)
        await manager.idle()
        assert (turn.project_root / records.load()[-1].output).read_bytes() == data

    def fail(coro):
        coro.close()
        raise RuntimeError

    monkeypatch.setattr(manager, "_start", fail)
    with pytest.raises(StorageError):
        manager.convert_manual(*args)
    assert records.load()[-1].state == "failed" and not manager.conversion_jobs(turn.store_root)


# ----- MCP step 2: one accepted request, the first save kept (R9, R13)
def _proposal(n: int = 1):
    from app.download_rules import proposed_download

    return proposed_download({"url": f"https://arxiv.org/pdf/{n}", "purpose": "p"})


def _raise(error: BaseException):
    def fail(*args, **kwargs):
        for value in args:
            if asyncio.iscoroutine(value):
                value.close()  # as _track does when it cannot start a task
        raise error
    return fail


@pytest.mark.asyncio
async def test_a_failed_queue_step_keeps_the_saved_request(tmp_path, monkeypatch):
    manager, turn = setup(tmp_path, approval="automatic")
    manager.begin_turn(turn)
    monkeypatch.setattr(manager, "_start", _raise(OSError("disk")))
    record = manager.accept_download(turn, _proposal(), request="r1")
    await manager.stop_watch(turn)
    assert (record.id, record.state, record.reason) == ("D1", "failed", "unexpected error")
    assert [r.id for r in DownloadStore(turn.store_root).load().requests] == ["D1"]
    assert turn.ids == ["D1"] and "download request D1 could not be queued" in manager.turn_warnings(turn)


@pytest.mark.asyncio
async def test_a_failed_enqueue_keeps_the_saved_conversion_and_starts_no_job(tmp_path, monkeypatch):
    manager = DownloadManager(settings_for(tmp_path), {}, converter=GatedConverter())
    turn = chat_turn(tmp_path, session="s" * 32, round_n=1, convert=True)
    convert_project(tmp_path, "a.pdf")
    monkeypatch.setattr(manager._queue, "enqueue", _raise(RuntimeError("x")))
    record = manager.accept_conversion(turn, "a.pdf", request="r1")
    assert (record.id, record.state) == ("C1", "failed")
    assert manager.conversion_jobs(turn.store_root) == {}
    assert "conversion request C1 could not be queued" in manager.turn_warnings(turn)


@pytest.mark.asyncio
async def test_a_failed_page_event_only_warns(tmp_path, monkeypatch):
    manager, turn = setup(tmp_path)
    manager.begin_turn(turn)
    monkeypatch.setattr(manager.events, "publish", _raise(RuntimeError("x")))
    record = manager.accept_download(turn, _proposal(), request="r1")
    await manager.stop_watch(turn)
    assert (record.id, record.state) == ("D1", "awaiting")
    assert [r.id for r in DownloadStore(turn.store_root).load().requests] == ["D1"]


@pytest.mark.asyncio
async def test_a_failed_page_event_during_enqueue_still_runs_the_job_once(tmp_path, monkeypatch):
    # Round 2, F9: the real publisher fails inside ConversionQueue.enqueue's change callback.
    converter = GatedConverter()
    manager = DownloadManager(settings_for(tmp_path), {}, converter=converter)
    turn = chat_turn(tmp_path, session="s" * 32, round_n=1, convert=True)
    convert_project(tmp_path, "a.pdf")
    monkeypatch.setattr(manager.events, "publish", _raise(RuntimeError("x")))
    record = manager.accept_conversion(turn, "a.pdf", request="r1")
    assert record.state == "queued"
    converter.release.set()
    await drain(manager)
    assert converter.calls == ["a.pdf"] and manager.conversion_jobs(turn.store_root) == {}
    job = await manager._queue.reserve_now(("x", "y"), "p")  # the slot was released
    assert job is not None
    manager._queue.finish_reserved(job)


@pytest.mark.asyncio
async def test_a_failed_status_write_keeps_the_request_and_warns(tmp_path, monkeypatch):
    # Round 2, F4: a display failure never fails a request the user can still approve.
    manager, turn = setup(tmp_path)
    manager.begin_turn(turn)
    monkeypatch.setattr("app.download_manager.write_turn_status", _raise(RuntimeError("disk")))
    record = manager.accept_download(turn, _proposal(), request="r1")
    await manager.stop_watch(turn)
    assert (record.id, record.state) == ("D1", "awaiting")
    assert "download status could not be written" in manager.turn_warnings(turn)


@pytest.mark.asyncio
async def test_a_failed_conversion_status_write_keeps_the_request_and_warns(tmp_path, monkeypatch):
    converter = GatedConverter()
    manager = DownloadManager(settings_for(tmp_path), {}, converter=converter)
    turn = chat_turn(tmp_path, session="s" * 32, round_n=1, convert=True)
    convert_project(tmp_path, "a.pdf")
    monkeypatch.setattr("app.download_manager.render_convert_status", _raise(RuntimeError("x")))
    record = manager.accept_conversion(turn, "a.pdf", request="r1")
    assert (record.id, record.state) == ("C1", "queued")
    assert "convert status could not be written" in manager.turn_warnings(turn)
    converter.release.set()
    await drain(manager)


@pytest.mark.asyncio
async def test_a_failed_mark_reports_the_stored_state(tmp_path, monkeypatch):
    # Round 3, F4: _enqueue saved "queued" before its worker failed to start.
    manager, turn = setup(tmp_path, approval="automatic")
    manager.begin_turn(turn)
    real_update = DownloadStore.update

    def update(self, rid, **changes):
        if changes.get("state") == "failed":
            raise StorageError("disk")
        return real_update(self, rid, **changes)

    monkeypatch.setattr(manager, "_start", _raise(RuntimeError("no task")))
    monkeypatch.setattr(DownloadStore, "update", update)
    record = manager.accept_download(turn, _proposal(), request="r1")
    await manager.stop_watch(turn)
    assert record.state == DownloadStore(turn.store_root).get("D1").state == "queued"
    assert ("download request D1 could not be queued, and could not be marked failed"
            in manager.turn_warnings(turn))


@pytest.mark.asyncio
async def test_a_failed_conversion_mark_reports_the_stored_state(tmp_path, monkeypatch):
    # Review round 1: the conversion read-back of _mark_failed (round 3, F4) is exercised too.
    from app.convert_store import ConversionStore

    convert_project(tmp_path, "a.pdf")
    manager = DownloadManager(settings_for(tmp_path), {}, converter=GatedConverter())
    turn = chat_turn(tmp_path, session="m" * 32, round_n=1, convert=True)
    manager.begin_turn(turn)
    real_update = ConversionStore.update

    def update(self, cid, **changes):
        if changes.get("state") == "failed":
            raise StorageError("disk")
        return real_update(self, cid, **changes)

    monkeypatch.setattr(manager._queue, "enqueue", _raise(RuntimeError("no slot")))
    monkeypatch.setattr(ConversionStore, "update", update)
    record = manager.accept_conversion(turn, "a.pdf", request="r1")
    assert record.state == ConversionStore(turn.store_root).load()[0].state == "queued"
    assert ("conversion request C1 could not be queued, and could not be marked failed"
            in manager.turn_warnings(turn))
    manager.end_turn(turn)


@pytest.mark.asyncio
async def test_a_failed_check_start_leaves_no_stranded_batch(tmp_path, monkeypatch):
    # Round 3, F16: the batch is rolled back, so the next request starts a check.
    manager, turn = setup(tmp_path, model_check=True)
    manager.begin_turn(turn)
    real = asyncio.create_task
    calls: list[int] = []

    def once(coro, **kwargs):
        if not calls and getattr(coro, "__name__", "") == "_run_batch":
            calls.append(1)
            raise RuntimeError("injected")
        return real(coro, **kwargs)

    monkeypatch.setattr("app.download_manager.asyncio.create_task", once)
    first = manager.accept_download(turn, _proposal(1), request="r1")
    second = manager.accept_download(turn, _proposal(2), request="r2")
    assert first.state == "failed" and second.state == "checking"
    assert manager._pending.get(turn) == ["D2"] and len(turn.checks) == 1
    for task in turn.checks:
        task.cancel()
    await asyncio.gather(*turn.checks, return_exceptions=True)
    await manager.stop_watch(turn)


# ----- MCP step 2: tools turns (R14, S2-2)
def _mcp_turn(turn: DownloadTurn) -> DownloadTurn:
    from app.download_manager import clear_request_spools

    clear_request_spools(turn.temp_dir)
    return replace(turn, channel="mcp", files={}, convert_files={})


@pytest.mark.asyncio
async def test_an_mcp_turn_shows_earlier_records_at_start_and_starts_no_watch(tmp_path):
    converter = GatedConverter()
    manager = DownloadManager(settings_for(tmp_path), {}, converter=converter)
    first = chat_turn(tmp_path, session="s" * 32, round_n=1, convert=True)
    convert_project(tmp_path, "a.pdf")
    manager.begin_turn(first); request_conversions(first, "a.pdf"); manager.harvest(first, final=True)
    await manager.stop_watch(first); manager.end_turn(first)
    second = _mcp_turn(chat_turn(tmp_path, session="s" * 32, round_n=2, convert=True, fresh=False))
    assert not second.spool.exists() and not second.convert_spool.exists()
    manager.begin_turn(second)
    assert second.watch is None
    assert set(convert_status(second)) == {"C1"}
    manager.harvest(second, final=True)
    assert manager.turn_warnings(second) == []
    manager.end_turn(second)
    converter.release.set()
    await drain(manager)


@pytest.mark.asyncio
async def test_a_request_file_on_an_mcp_turn_is_ignored_with_a_warning(tmp_path):
    manager, turn = setup(tmp_path, approval="automatic")
    turn = _mcp_turn(turn)
    manager.begin_turn(turn)
    turn.spool.mkdir()  # the agent made it
    drop(turn, "d1", url="https://arxiv.org/pdf/1", purpose="p")
    manager.harvest(turn, final=True)
    assert DownloadStore(turn.store_root).load().requests == []
    assert manager.turn_warnings(turn) == [
        "download request files were ignored: this turn used Delibra's tools (d1.json)"]


@pytest.mark.asyncio
async def test_a_conversion_only_mcp_turn_clears_and_scans_both_spools(tmp_path):
    # Round 2, F10: a stale download file is cleared at start; a new one is named at exit.
    manager = DownloadManager(settings_for(tmp_path), {}, converter=GatedConverter())
    files_turn = chat_turn(tmp_path, session="s" * 32, round_n=1, convert=True)
    (files_turn.spool / "d9.json").write_text("{}")
    turn = _mcp_turn(replace(files_turn, policy=replace(files_turn.policy, enabled=False)))
    manager.begin_turn(turn)
    manager.harvest(turn, final=True)
    assert manager.turn_warnings(turn) == []
    turn.spool.mkdir()
    (turn.spool / "d1.json").write_text("{}")
    manager.harvest(turn, final=True)
    assert manager.turn_warnings(turn) == [
        "download request files were ignored: this turn used Delibra's tools (d1.json)"]
    manager.end_turn(turn)


def test_stray_names_are_bounded_and_safe_to_show(tmp_path):
    # Round 3, F18: undecodable bytes and controls never reach a page; at most three names.
    import os

    from app.download_manager import display_name, stray_request_warnings

    # Linux allows undecodable names (APFS refuses them with EILSEQ): checked on the function.
    assert display_name(os.fsdecode(b"bad\xff\x1b.json")) == "bad\\xff?.json"
    spool = tmp_path / "convert" / "requests"
    spool.mkdir(parents=True)
    (spool / "bad\x1b\u202e.json").write_text("{}")
    [warning] = stray_request_warnings(tmp_path)
    assert "bad??.json" in warning
    assert json.loads(json.dumps(warning)) == warning and warning.encode("utf-8")
    for n in range(5):
        (spool / f"c{n}.json").write_text("{}")
    [warning] = stray_request_warnings(tmp_path)
    assert warning.endswith(", …)") and warning.count(".json") == 3
    long_root = tmp_path / "long"
    (long_root / "convert" / "requests").mkdir(parents=True)
    (long_root / "convert" / "requests" / ("x" * 200)).write_text("{}")
    [warning] = stray_request_warnings(long_root)  # review round 1: the only name, so it is shown
    assert f"({'x' * 64})" in warning and "x" * 65 not in warning


def test_stray_names_never_follow_a_linked_parent(tmp_path):
    # Review round 1: a symlink at convert/ (not only at requests/) is never followed.
    from app.download_manager import stray_request_warnings

    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "requests").mkdir(parents=True)
    (elsewhere / "requests" / "secret-name.json").write_text("{}")
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "convert").symlink_to(elsewhere, target_is_directory=True)
    assert stray_request_warnings(root) == []


def test_tool_turn_notes_name_the_tools_and_leave_no_spool(tmp_path) -> None:
    from app.download_manager import turn_spool_notes

    (tmp_path / "downloads" / "requests").mkdir(parents=True)
    (tmp_path / "downloads" / "requests" / "d9.json").write_text("{}")
    notes = "".join(turn_spool_notes(tmp_path, DownloadPolicy(enabled=True, convert=True), agent="codex",
                                     channel="mcp"))
    assert "request_download tool" in notes and "request_conversion tool" in notes
    assert "requests/" not in notes
    assert not (tmp_path / "downloads" / "requests").exists() and not (tmp_path / "convert" / "requests").exists()
    assert (tmp_path / "downloads").is_dir() and (tmp_path / "convert").is_dir()


@pytest.mark.asyncio
async def test_converted_markdown_is_saved_only_inside_the_saving_gate(tmp_path):
    """A workflow's writing turn holds the gate; a save by another agent waits for it (WF1, R7)."""

    from contextlib import asynccontextmanager

    from app.convert_store import ConversionStore

    manager, turn = setup(tmp_path)
    source = turn.project_root / "report.pdf"
    source.write_bytes(b"%PDF-1.7 synthetic file")
    opened, asked = asyncio.Event(), []

    async def fake(staged, **kwargs):
        return ConvertResult("converted", None, b"Sample report", "pdf")

    @asynccontextmanager
    async def gate(project_id, session_id, path):
        asked.append((project_id, session_id, path))
        await opened.wait()
        yield

    manager.converter, manager.saving = fake, gate
    saved_as = converted_output("raw", source.name)
    row = manager.convert_manual(turn.project_root, turn.store_root, turn.project_id, "raw", source.name)
    await until(lambda: bool(asked))
    assert asked == [("p1", "", saved_as)]
    assert not list(turn.project_root.rglob("*.md"))
    opened.set()
    await drain(manager)
    saved = next(item for item in ConversionStore(turn.store_root).load() if item.id == row.id)
    assert saved.state == "converted" and (turn.project_root / saved.output).read_bytes() == b"Sample report"
