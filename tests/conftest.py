from __future__ import annotations

import atexit
from collections.abc import Iterator
from hashlib import sha256
import os
from pathlib import Path
import shutil
import signal
import tempfile

# Before any `app` import. app/main.py builds `app = create_app()` at import,
# which reads $DELIBRA_HOME/config.json (default ~/.delibra), and about twenty
# test modules import it while pytest collects -- before any fixture runs. So
# each pytest process (the controller and every xdist worker loads this file)
# gets its own empty home under the repo's git-ignored tmp/, never /tmp and
# never the operator's, removed when that process exits. Tests that need a
# home still get their own: see _private_delibra_home below.
_IMPORT_HOME_ROOT = Path(__file__).resolve().parents[1] / "tmp" / "pytest-home"
_IMPORT_HOME_ROOT.mkdir(parents=True, exist_ok=True)
_IMPORT_HOME = tempfile.mkdtemp(prefix="import-", dir=_IMPORT_HOME_ROOT)
os.environ["DELIBRA_HOME"] = _IMPORT_HOME
atexit.register(shutil.rmtree, _IMPORT_HOME, ignore_errors=True)

# A script that starts pytest with `&` makes it ignore SIGINT, and every process a test
# starts inherits that, so the tests that interrupt one would wait until they time out.
if signal.getsignal(signal.SIGINT) == signal.SIG_IGN:
    signal.signal(signal.SIGINT, signal.default_int_handler)

import pytest  # noqa: E402

from app.models import AutoArtifact, AutoParticipant, AutoRunRecord  # noqa: E402
from app.storage import ProjectStore  # noqa: E402


# Browser tests run in this many xdist groups: at most this many Chromium
# pages at once (measured 2026-11-19: 1 group ~91 s wall, 2 ~59 s, 3 ~60 s).
BROWSER_GROUPS = 2
BROWSER_DIR = Path(__file__).resolve().parent / "browser"


@pytest.hookimpl(tryfirst=True)  # before xdist reads the groups off the items
def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Keep the browser tests to BROWSER_GROUPS xdist workers, one test at a time each.

    They pass serially, but with a Chromium and a live server on every one of
    ten workers, some of them lose a timing race (a scroll position read
    before a timeline swap landed was seen). Two of the races seen first were
    real bugs and are fixed (a question added twice; a test helper that
    swapped the whole page into #auto-status), but ten browsers at once were
    never shown stable, so they stay grouped. Grouping keeps every one of them
    in the run; `--dist loadgroup` (pytest.ini) sends each group, whole files
    at a time, to a single worker. No effect without xdist.
    """

    # By folder as well as by marker, so a browser test that forgets the
    # marker is still grouped.
    browser = [
        item
        for item in items
        if BROWSER_DIR in item.path.parents or item.get_closest_marker("browser") is not None
    ]
    files = sorted({item.path for item in browser})
    for item in browser:
        group = files.index(item.path) % BROWSER_GROUPS
        item.add_marker(pytest.mark.xdist_group(f"browser-{group}"))


@pytest.fixture(autouse=True)
def _no_dns_for_access_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    """Requested hosts are looked up for private-address warnings: never on the real
    network in tests (a test that checks the warning passes its own resolver)."""

    from app import access_requests

    monkeypatch.setattr(access_requests, "system_resolve", lambda host: [])


@pytest.fixture(autouse=True, scope="session")
def simulated_macos_platform() -> Iterator[None]:
    """Ubuntu U1: the suite tests Delibra as on macOS on every OS, so fake providers and
    code-execution tests also run on the Ubuntu VM. Tests of Linux behaviour monkeypatch
    current_system to "linux" themselves, which overrides this.

    Session-scoped with its own MonkeyPatch: a test that calls `monkeypatch.undo()`
    mid-test (test_runner has one) must not undo this too, and a test's patch then
    restores the simulated value, never the real one."""

    import importlib

    with pytest.MonkeyPatch.context() as patch:
        # The one seam: every platform check goes through app.platform_support.
        patch.setattr(importlib.import_module("app.platform_support"), "current_system", lambda: "darwin")
        yield


@pytest.fixture(autouse=True)
def _private_delibra_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point DELIBRA_HOME at this test's own (absent) folder.

    Settings.from_env() falls back to ~/.delibra, so a test that reads the
    environment without setting DELIBRA_HOME would read the operator's real
    config.json -- its result would depend on that machine, and parallel
    workers would share it. A test that needs a populated home still sets
    DELIBRA_HOME itself; monkeypatch applies its value over this one.
    """

    monkeypatch.setenv("DELIBRA_HOME", str(tmp_path / "delibra-home"))


@pytest.fixture
def reserve_auto_run():
    """Return a test helper that publishes an active Auto reservation."""

    def reserve(
        store: ProjectStore,
        *,
        auto_id: str = "a" * 32,
    ) -> AutoRunRecord:
        topic = b"Original topic"
        baseline = b""
        sessions = store.list_sessions()
        record = AutoRunRecord(
            id=auto_id,
            project_id=store.project.id,
            number=None,
            status="preparing",
            agreement_policy="all_agree",
            preparation_enabled=True,
            max_cycles=3,
            current_cycle=0,
            next_participant=0,
            participants=[
                AutoParticipant(
                    session_id=session.id,
                    name=session.name,
                    agent=session.agent,
                    model=session.model,
                    effort=session.effort,
                )
                for session in sessions
            ],
            topic=AutoArtifact("topic.md", sha256(topic).hexdigest()),
            baseline=AutoArtifact("baseline.md", sha256(baseline).hexdigest()),
            baseline_entries=[],
            preparations=[],
            discussion=[],
            active_key=None,
            future_turn_timeout_seconds=900,
            active_timeout=None,
            stop_requested=False,
            created_at="2026-07-19T00:00:00Z",
            started_at=None,
            finished_at=None,
            terminal_reason=None,
        )
        record.number = store.reserve_auto_run_number()
        store.create_auto_run(record, topic=topic, baseline=baseline)
        store.publish_auto_reservation(auto_id)
        return record

    return reserve


@pytest.fixture(scope="session")  # per xdist worker: each probes once
def converter_python() -> str:
    """The converter pack's interpreter; a missing pack fails (never skips) the test."""

    import asyncio

    from app import converter_env

    asyncio.run(converter_env.probe_main_env())  # the same selection as `status` (re-review PK-5)
    state = converter_env.refresh(converter_env.default_home())
    if state.selected is None:
        pytest.fail(f"the converter pack is not installed: scripts/setup_env.sh --pack all ({state.reason})")
    if state.selected.formats is not None:
        pytest.fail("Use a separate Full development checkout with --pack all")
    return state.selected.python


@pytest.fixture(autouse=True)
def fresh_sandbox_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.platform_support._sandbox_policy", None)


@pytest.fixture
def blocked_codex(monkeypatch: pytest.MonkeyPatch):
    from app import platform_support as ps
    from tests.platform_marks import converter_not_qualified

    converter_not_qualified(monkeypatch)
    monkeypatch.setattr(ps, "current_system", lambda: "linux")
    monkeypatch.setattr(ps, "read_host", lambda: ps.Host("ubuntu", "24.04", "aarch64"))
    monkeypatch.setattr(ps, "_sandbox_state", ps.BWRAP_BLOCKED)
    return ps


@pytest.fixture
def unlock_pack(tmp_path, monkeypatch):
    import os
    import subprocess
    from pathlib import Path
    from app import converter_env as ce
    generation = os.environ.get("DELIBRA_TEST_PDF_GENERATION")
    if not generation:
        selected = ce.refresh(tmp_path).selected
        assert selected and selected.formats is None
        return selected.python
    gen = Path(generation).resolve()
    monkeypatch.setenv(ce.OVERRIDE_ENV, str(gen.parent))
    selected = ce.refresh(tmp_path, main_env_ok=False).selected
    assert selected and selected.generation == gen and selected.formats == ("pdf",)
    inventory = subprocess.check_output([selected.python, "-I", "-c",
        "import importlib.metadata as m; print(*[d.name.lower()+'=='+d.version for d in m.distributions()])"],
        text=True).split()
    assert {p for p in inventory if p.split("==")[0] not in ("pip", "setuptools", "wheel")} == {
        "pycryptodome==4.7.0", "pypdf==7.1.0"}
    return selected.python
