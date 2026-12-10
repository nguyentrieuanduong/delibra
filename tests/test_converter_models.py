from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

import app.converter_models as cm
from app.converter import hub
from app.converter_models import (
    MANIFEST_NAME, MODEL_REPOS, READY_NAME, check_updates, download_models, installed_models,
    load_check, mark_interrupted, models_dir, models_state, ready_models_dir, remove_models,
    resolve_revision,
)
from tests.ocr_fixtures import SHIPPED_OCR_FILES, known_ocr_files, ocr_bytes, write_ocr_files  # noqa: F401
from tests.platform_marks import MAC

SHA = "a" * 40


def fake_hub(tmp_path: Path, *, fail: str = "", body: str = "") -> Path:
    """A hub.py stand-in: `download` writes a weights file and metadata per repo."""

    script = tmp_path / "fakehub" / "hub.py"
    script.parent.mkdir(exist_ok=True)
    script.write_text(
        "import json, os, sys, pathlib\n"
        f"open({str(tmp_path / 'hub-calls.txt')!r}, 'a').write(' '.join(sys.argv[1:]) + "
        "'|' + os.environ.get('HF_HOME', '') + '|' + os.environ.get('HF_HUB_CACHE', '') + '\\n')\n"
        + body +
        f"if {fail!r}:\n    print(json.dumps({{'error': {fail!r}}})); raise SystemExit(1)\n"
        "if sys.argv[1] == 'check':\n"
        "    print(json.dumps({'repos': {r: {'refs': [{'name': 'main', 'kind': 'branch', 'commit': 'b' * 40}],"
        " 'commits': [{'commit': 'b' * 40, 'title': 't', 'date': None}, {'commit': 'c' * 40, 'title': 'u', 'date': None}]}"
        " for r in sys.argv[2:]}}))\n"
        "else:\n"
        "    dest, models, rest, pairs, files = pathlib.Path(sys.argv[2]), [], sys.argv[3:], [], []\n"
        "    while rest:\n"
        "        item = rest.pop(0)\n"
        "        if item == '--file':\n"
        "            files.append(rest.pop(0).split('=', 1)[0])\n"
        "        else:\n"
        "            pairs.append(item)\n"
        "    for pair in pairs:\n"
        "        repo, rev = pair.split('=', 1)\n"
        "        folder = dest / repo.replace('/', '--'); folder.mkdir(parents=True)\n"
        "        (folder / 'weights.bin').write_bytes(b'model')\n"
        "        models.append({'repo_id': repo, 'revision': rev, 'commit': 'b' * 40})\n"
        "    for name in files:\n"
        "        (dest / 'RapidOcr').mkdir(parents=True, exist_ok=True)\n"
        "        (dest / 'RapidOcr' / name).write_bytes(b'ocr ' + name.encode())\n"
        "    print(json.dumps({'models': models, 'files': [{'name': name} for name in files]}))\n",
        encoding="utf-8",
    )
    return script


async def passes(home: Path, staged: Path) -> str | None:
    return None


def marker_only_install(home: Path) -> Path:
    """A set with the ready marker and no OCR files (as copied from macOS)."""
    target = models_dir(home)
    target.mkdir(parents=True)
    (target / "old.bin").write_text("old models")
    (target / READY_NAME).write_text("x")
    return target


def old_install(home: Path) -> Path:
    target = marker_only_install(home)
    write_ocr_files(target)
    return target


# ----- hub.py, with a fake Hugging Face API
def test_check_lists_refs_and_at_most_twenty_commits() -> None:
    ref = SimpleNamespace(name="main", target_commit="b" * 40)
    tag = SimpleNamespace(name="v2.3.0", target_commit="c" * 40)
    commits = [SimpleNamespace(commit_id=f"{n:040x}", title=f"c{n}", created_at=datetime(2026, 1, 1, tzinfo=timezone.utc))
               for n in range(30)]
    api = SimpleNamespace(list_repo_refs=lambda repo: SimpleNamespace(branches=[ref], tags=[tag]),
                          iter_commits=lambda repo: iter(commits))
    result = hub.check(api, ["org/a"])["repos"]["org/a"]
    assert [(r["name"], r["kind"]) for r in result["refs"]] == [("main", "branch"), ("v2.3.0", "tag")]
    assert len(result["commits"]) == 20 and result["commits"][0]["commit"] == f"{0:040x}"


def test_download_uses_docling_tools_folder_names_and_records_the_commit(tmp_path) -> None:
    calls = []

    def snapshot(*, repo_id, revision, local_dir):
        calls.append((repo_id, revision, local_dir))
        meta = Path(local_dir) / ".cache" / "huggingface" / "download"
        meta.mkdir(parents=True)
        (meta / "config.json.metadata").write_text(f"{SHA}\netag\n1.0\n")
        return str(local_dir)

    result = hub.download(snapshot, tmp_path, [("docling-project/docling-models", "v2.3.0")])
    assert calls == [("docling-project/docling-models", "v2.3.0", tmp_path / "docling-project--docling-models")]
    assert result == {"models": [{"repo_id": "docling-project/docling-models", "revision": "v2.3.0", "commit": SHA}]}


def test_the_default_repos_are_docling_s(tmp_path) -> None:
    # In a child process with HOME in tmp: importing Docling writes caches under HOME.
    probe = (
        "import inspect\n"
        "from docling.datamodel.pipeline_options import LayoutObjectDetectionOptions\n"
        "from docling.models.stages.table_structure.table_structure_model import TableStructureModel\n"
        "s = LayoutObjectDetectionOptions().model_spec\n"
        "repos = [(s.repo_id, s.revision)] + [(o.merge_with(s.repo_id, s.revision).repo_id, o.merge_with(s.repo_id, s.revision).revision) for o in s.engine_overrides.values()]\n"
        "src = inspect.getsource(TableStructureModel.download_models)\n"
        "rev = src.split('revision=\"')[1].split('\"')[0]\n"
        "print(repr(repos + [('docling-project/docling-models', rev)]))\n"
    )
    found = subprocess.run([sys.executable, "-I", "-c", probe], capture_output=True, text=True,
                           env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "HF_HUB_OFFLINE": "1"})
    if found.returncode != 0:
        pytest.skip("docling is not importable here")
    assert eval(found.stdout.strip()) == list(MODEL_REPOS)


# ----- install / update / choose version
@pytest.mark.asyncio
async def test_a_download_lands_in_place_with_a_manifest(tmp_path) -> None:
    home = tmp_path / "home"
    assert models_state(home).status == "absent"

    await download_models(home, hub=fake_hub(tmp_path), self_test=passes)

    assert ready_models_dir(home) == models_dir(home)
    assert models_state(home).status == "ready"
    manifest = json.loads((models_dir(home) / MANIFEST_NAME).read_text())
    hf = [m for m in manifest["models"] if m["repo_id"] != cm.OCR_SOURCE]  # Linux adds RapidOCR's entry
    assert [m["repo_id"] for m in hf] == [repo for repo, _rev in MODEL_REPOS]
    assert all(m["default"] and m["commit"] == "b" * 40 and m["downloaded_at"] for m in hf)
    rows = installed_models(home)
    assert [(r.repo_id, r.revision, r.commit, r.size_bytes) for r in rows][0] == (MODEL_REPOS[0][0], "main", "b" * 40, 5)
    calls = (tmp_path / "hub-calls.txt").read_text().split("|")
    assert Path(calls[1]).is_relative_to(home / "models") and Path(calls[2]).is_relative_to(home / "models")
    assert not [p for p in (home / "models").iterdir() if ".staging" in p.name or ".old" in p.name]


@pytest.mark.asyncio
async def test_a_failed_self_test_keeps_the_old_models(tmp_path) -> None:
    home = tmp_path / "home"
    target = old_install(home)

    async def fails(home: Path, staged: Path) -> str | None:
        assert (staged / MODEL_REPOS[0][0].replace("/", "--") / "weights.bin").exists()
        return "self-test failed: converter error: RuntimeError"

    await download_models(home, hub=fake_hub(tmp_path), self_test=fails)

    assert (target / "old.bin").read_text() == "old models" and ready_models_dir(home) == target
    state = models_state(home)
    assert (state.status, state.error) == ("ready", None)
    assert json.loads((home / "models" / "docling-status.json").read_text())["error"] == (
        "self-test failed: converter error: RuntimeError")
    assert not [p for p in (home / "models").iterdir() if ".staging" in p.name]


@pytest.mark.asyncio
async def test_a_failed_download_keeps_the_old_models_and_nothing_half_written(tmp_path) -> None:
    home = tmp_path / "home"
    target = old_install(home)
    await download_models(home, hub=fake_hub(tmp_path, fail="no network"), self_test=passes)
    assert (target / "old.bin").exists()
    assert "no network" in json.loads((home / "models" / "docling-status.json").read_text())["error"]
    assert not [p for p in (home / "models").iterdir() if ".staging" in p.name]


@pytest.mark.asyncio
async def test_a_chosen_version_is_recorded_as_not_default(tmp_path) -> None:
    home = tmp_path / "home"
    chosen = {MODEL_REPOS[2][0]: "c" * 40}
    await download_models(home, chosen, hub=fake_hub(tmp_path), self_test=passes)
    by_repo = {r.repo_id: r for r in installed_models(home)}
    assert (by_repo[MODEL_REPOS[2][0]].revision, by_repo[MODEL_REPOS[2][0]].default) == ("c" * 40, False)
    assert by_repo[MODEL_REPOS[0][0]].default is True
    assert f"{MODEL_REPOS[2][0]}={'c' * 40}" in (tmp_path / "hub-calls.txt").read_text()


def test_an_install_without_a_manifest_reads_the_snapshot_metadata(tmp_path) -> None:
    home = tmp_path / "home"
    target = old_install(home)
    meta = target / MODEL_REPOS[0][0].replace("/", "--") / ".cache" / "huggingface" / "download"
    meta.mkdir(parents=True)
    (meta / "config.json.metadata").write_text(f"{SHA}\netag\n1.0\n")
    rows = {r.repo_id: r for r in installed_models(home)}
    assert rows[MODEL_REPOS[0][0]].commit == SHA
    assert rows[MODEL_REPOS[2][0]].commit is None  # shown as "unknown"


# ----- check for updates
@pytest.mark.asyncio
async def test_a_check_is_stored_and_a_failure_changes_nothing(tmp_path) -> None:
    home = tmp_path / "home"
    await check_updates(home, hub=fake_hub(tmp_path))
    stored = load_check(home)
    assert set(stored["repos"]) == {repo for repo, _rev in MODEL_REPOS} and stored["checked_at"]

    offline = tmp_path / "offline"
    offline.mkdir()
    await check_updates(home, hub=fake_hub(offline, fail="ConnectionError: offline"))
    failed = load_check(home)
    assert failed["error"] == "ConnectionError: offline"
    assert ready_models_dir(home) is None


# ----- choose version: validation
CHECK = {"repos": {"org/a": {"refs": [{"name": "main", "kind": "branch", "commit": "b" * 40},
                                      {"name": "v1", "kind": "tag", "commit": "d" * 40}],
                             "commits": [{"commit": "1234567" + "e" * 33, "title": "", "date": None}]}}}


@pytest.mark.parametrize("selected, sha, revision", [
    ("main", "", "main"), ("v1", "", "v1"), ("1234567" + "e" * 33, "", "1234567" + "e" * 33),
    ("main", "f" * 40, "f" * 40), ("main", "1234567", "1234567" + "e" * 33), ("main", " 1234567e ", "1234567" + "e" * 33),
])
def test_valid_revisions(selected, sha, revision) -> None:
    assert resolve_revision("org/a", selected, sha, CHECK) == revision


@pytest.mark.parametrize("selected, sha, reason", [
    ("other", "", "not a listed version"), ("main", "123456", "40 hex characters"),
    ("main", "zz34567", "40 hex characters"), ("main", "abcdef0", "does not match a listed commit"),
    ("main", "g" * 40, "40 hex characters"), ("main", "-r main", "40 hex characters"),
])
def test_invalid_revisions_are_refused(selected, sha, reason) -> None:
    with pytest.raises(ValueError, match=reason):
        resolve_revision("org/a", selected, sha, CHECK)


# ----- remove, restart
def test_remove_deletes_the_models(tmp_path) -> None:
    home = tmp_path / "home"
    old_install(home)
    remove_models(home)
    assert not models_dir(home).exists() and models_state(home).status == "absent"


def test_startup_cleans_staging_and_marks_an_interrupted_action(tmp_path) -> None:
    home = tmp_path / "home"
    target = old_install(home)
    (home / "models" / "docling.staging-1234" / "x").mkdir(parents=True)
    (home / "models" / "docling.old-5678").mkdir()
    (home / "models" / "docling-status.json").write_text('{"status": "downloading"}')

    mark_interrupted(home)

    assert sorted(p.name for p in (home / "models").iterdir()) == ["docling", "docling-status.json"]
    assert (target / "old.bin").exists()
    assert json.loads((home / "models" / "docling-status.json").read_text())["error"] == "interrupted"


@pytest.mark.asyncio
async def test_a_cancelled_download_stops_the_tool_and_keeps_the_old_models(tmp_path) -> None:
    home = tmp_path / "home"
    target = old_install(home)
    pid_file = tmp_path / "pid"
    hub_script = fake_hub(tmp_path, body=f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\nimport time\ntime.sleep(30)\n")
    task = asyncio.create_task(download_models(home, hub=hub_script, self_test=passes))
    for _ in range(300):
        if pid_file.exists() and pid_file.read_text():
            break
        await asyncio.sleep(0.02)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)
    assert (target / "old.bin").exists()


@MAC
@pytest.mark.asyncio
async def test_the_real_self_test_needs_working_models(tmp_path) -> None:
    from app.converter_models import run_self_test

    models = os.environ.get("DELIBRA_TEST_DOCLING_MODELS")
    if not models:
        pytest.skip("set DELIBRA_TEST_DOCLING_MODELS to a downloaded models folder")
    assert await run_self_test(tmp_path, Path(models)) is None
    (tmp_path / "empty").mkdir()
    assert (await run_self_test(tmp_path, tmp_path / "empty")).startswith("self-test failed: structure lost")


# ----- Task 14 review round 1
@pytest.mark.asyncio
async def test_each_run_has_its_own_cache_and_survives_another_runs_cleanup(tmp_path) -> None:
    home = tmp_path / "home"
    slow = fake_hub(tmp_path, body=(
        "import time\nmine = pathlib.Path(os.environ['HF_HOME']); mine.mkdir(parents=True, exist_ok=True)\n"
        "(mine / 'blob').write_text('x')\n"
        "if sys.argv[1] == 'download':\n    time.sleep(1.0)\n"
        "    assert (mine / 'blob').exists(), 'another run deleted my cache'\n"
    ).replace("import time\n", "import time, pathlib\n"))
    await asyncio.gather(download_models(home, hub=slow, self_test=passes), check_updates(home, hub=slow))
    assert models_state(home).status == "ready"
    homes = [line.split("|")[1] for line in (tmp_path / "hub-calls.txt").read_text().splitlines()]
    assert len(set(homes)) == 2 and all("docling.hf-cache-" in path for path in homes)
    assert not list((home / "models").glob("docling.hf-cache*"))


@pytest.mark.asyncio
async def test_a_conversion_waits_for_the_self_test_and_swap(tmp_path) -> None:
    home = tmp_path / "home"
    slot = asyncio.Semaphore(1)
    order: list[str] = []
    entered = asyncio.Event()

    async def slow_test(home: Path, staged: Path) -> str | None:
        entered.set()
        await asyncio.sleep(0.2)
        order.append("self-test")
        return None

    async def conversion() -> None:
        await entered.wait()
        async with slot:
            order.append("conversion sees " + ("new" if (models_dir(home) / MANIFEST_NAME).exists() else "old"))

    await asyncio.gather(download_models(home, hub=fake_hub(tmp_path), self_test=slow_test, slot=lambda: slot),
                         conversion())
    assert order == ["self-test", "conversion sees new"]


def _old(home: Path, stamp: str, ready: bool) -> Path:
    folder = home / "models" / f"docling.old-{stamp}-{'a' * 8}"
    folder.mkdir(parents=True)
    (folder / "w.bin").write_text(stamp)
    if ready:
        (folder / READY_NAME).write_text("x")
    return folder


def test_startup_restores_the_newest_ready_old_set_cut_between_renames(tmp_path) -> None:
    home = tmp_path / "home"
    _old(home, "20261119T010000Z", ready=True)
    _old(home, "20261119T020000Z", ready=True)
    _old(home, "20261119T030000Z", ready=False)  # a later, broken leftover
    (home / "models" / "docling.staging-1").mkdir()
    mark_interrupted(home)
    assert (models_dir(home) / "w.bin").read_text() == "20261119T020000Z"
    assert sorted(p.name for p in (home / "models").iterdir()) == ["docling"]


@pytest.mark.parametrize("name", ["docling.selftest-1", "docling.partial", "docling.removing-1",
                                  "docling.hf-cache-1", "docling.hf-cache", "docling.staging-2"])
def test_startup_removes_every_kind_of_leftover(tmp_path, name) -> None:
    home = tmp_path / "home"
    old_install(home)
    (home / "models" / name).mkdir()
    mark_interrupted(home)
    assert not (home / "models" / name).exists() and (models_dir(home) / "old.bin").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("stdout", ["not json", "[1]", "{}"])
async def test_a_tool_without_an_answer_fails_the_download(tmp_path, stdout) -> None:
    home = tmp_path / "home"
    script = tmp_path / "quiet.py"
    script.write_text(f"print({stdout!r})\n")
    await download_models(home, hub=script, self_test=passes)
    data = json.loads((home / "models" / "docling-status.json").read_text())
    assert (data["status"], data["error"]) == ("failed", "the model tool gave no answer")


@pytest.mark.asyncio
async def test_any_error_ends_in_failed_never_downloading(tmp_path) -> None:
    home = tmp_path / "home"

    async def breaks(home: Path, staged: Path) -> str | None:
        raise ValueError("unexpected")

    await download_models(home, hub=fake_hub(tmp_path), self_test=breaks)
    assert json.loads((home / "models" / "docling-status.json").read_text())["status"] == "failed"
    assert models_state(home).status == "failed"


@pytest.mark.asyncio
async def test_a_failed_swap_puts_the_old_models_back(tmp_path, monkeypatch) -> None:
    import app.converter_models as cm

    home = tmp_path / "home"
    target = old_install(home)
    real_replace = os.replace

    def failing(src, dst):
        if Path(src).name.startswith("docling.staging-") and Path(dst) == target:
            raise OSError("disk full")
        return real_replace(src, dst)

    monkeypatch.setattr(cm.os, "replace", failing)
    await download_models(home, hub=fake_hub(tmp_path), self_test=passes)
    assert (target / "old.bin").exists() and ready_models_dir(home) == target


@pytest.mark.asyncio
async def test_a_chosen_commit_equal_to_the_default_is_default(tmp_path) -> None:
    home = tmp_path / "home"
    (home / "models").mkdir(parents=True)
    (home / "models" / "docling-check.json").write_text(json.dumps({"repos": {
        MODEL_REPOS[0][0]: {"refs": [{"name": "main", "kind": "branch", "commit": "b" * 40}], "commits": []}}}))
    await download_models(home, {MODEL_REPOS[0][0]: "b" * 40}, hub=fake_hub(tmp_path), self_test=passes)
    assert {r.repo_id: r.default for r in installed_models(home)}[MODEL_REPOS[0][0]] is True


def test_remove_drops_ready_first_and_leaves_no_folder(tmp_path) -> None:
    home = tmp_path / "home"
    old_install(home)
    remove_models(home)
    assert ready_models_dir(home) is None
    assert sorted(p.name for p in (home / "models").iterdir()) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("result, verdict", [
    (("converted", None, b"x checks that the PDF models load\n| Alpha | 1 |"), None),
    (("converted", "structure lost; converted with pypdf (Docling: x)", b"checks that the PDF models load | Alpha"),
     "self-test failed: structure lost; converted with pypdf (Docling: x)"),
    (("converted", None, b"checks that the PDF models load, no table"), "self-test failed: the test PDF did not convert with tables"),
    (("failed", "converter error: RuntimeError", None), "self-test failed: converter error: RuntimeError"),
])
async def test_the_self_test_verdict(tmp_path, monkeypatch, result, verdict) -> None:
    import app.doc_convert as dc
    from app.converter_models import run_self_test

    async def fake_convert(staged, **kwargs):
        if staged.name == "selftest-ocr.pdf":  # Linux only: the OCR page reads
            return dc.ConvertResult("converted", None, b"Delibra OCR self-test page quick brown fox", "pdf")
        return dc.ConvertResult(result[0], result[1], result[2], "pdf")

    monkeypatch.setattr(dc, "convert_file", fake_convert)
    assert await run_self_test(tmp_path, tmp_path / "models") == verdict


def test_check_fetches_at_most_twenty_commits_lazily() -> None:
    pulled = []

    def endless():
        n = 0
        while True:
            pulled.append(n)
            yield SimpleNamespace(commit_id=f"{n:040x}", title="t", created_at=None)
            n += 1

    api = SimpleNamespace(list_repo_refs=lambda repo: SimpleNamespace(branches=[], tags=[]),
                          iter_commits=lambda repo: endless())
    result = hub.check(api, ["org/a"])["repos"]["org/a"]
    assert len(result["commits"]) == 20 and len(pulled) <= 21



def test_startup_cleanup_never_stops_the_app(tmp_path, monkeypatch, caplog) -> None:
    import app.converter_models as cm

    home = tmp_path / "home"
    _old(home, "20261119T010000Z", ready=True)  # no docling: a restore is due
    (home / "models" / "docling.staging-1").mkdir()

    def broken(*args, **kwargs):
        raise OSError("read-only file system")

    monkeypatch.setattr(cm.os, "replace", broken)
    monkeypatch.setattr(cm.shutil, "rmtree", broken)
    mark_interrupted(home)  # must not raise
    assert "read-only file system" in caplog.text


@pytest.mark.asyncio
async def test_a_status_write_after_the_swap_keeps_the_new_models(tmp_path, monkeypatch, caplog) -> None:
    import app.converter_models as cm

    home = tmp_path / "home"
    old_install(home)
    real_write = cm._write_status

    def write(home_, status, error=None):
        if status == "ready":
            raise OSError("disk full")
        return real_write(home_, status, error)

    monkeypatch.setattr(cm, "_write_status", write)
    await download_models(home, hub=fake_hub(tmp_path), self_test=passes)
    assert (models_dir(home) / MANIFEST_NAME).exists()  # the new set stays in place
    assert models_state(home).status == "ready"  # not "downloading", not "failed"
    assert "disk full" in caplog.text


# Ubuntu U3: hub.py fetches RapidOCR's pinned files (fake opener; no network).
class _Body(io.BytesIO):
    def __enter__(self): return self
    def __exit__(self, *exc): self.close()


OCR_URL = "https://www.modelscope.cn/models/RapidAI/RapidOCR/resolve/v3.10.0/onnx/x.onnx"


def test_a_pinned_file_lands_only_with_its_sha256(tmp_path) -> None:
    data = b"onnx-bytes"
    found = hub.fetch_file(lambda url, timeout: _Body(data), tmp_path / "RapidOcr", "x.onnx", OCR_URL,
                           hashlib.sha256(data).hexdigest())
    assert (tmp_path / "RapidOcr" / "x.onnx").read_bytes() == data
    assert found == {"name": "x.onnx", "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}


@pytest.mark.parametrize("name, url, digest, error", [
    ("x.onnx", OCR_URL, "0" * 64, "SHA-256 mismatch"),
    ("x.onnx", "http://www.modelscope.cn/models/RapidAI/RapidOCR/resolve/x", None, "refused"),
    ("x.onnx", "https://example.com/x.onnx", None, "refused"),
    ("../x.onnx", OCR_URL, None, "refused"),
])
def test_a_wrong_hash_host_or_name_is_refused_and_leaves_nothing(tmp_path, name, url, digest, error) -> None:
    data = b"onnx-bytes"
    with pytest.raises(ValueError, match=error):
        hub.fetch_file(lambda u, timeout: _Body(data), tmp_path / "RapidOcr", name, url,
                       digest or hashlib.sha256(data).hexdigest())
    assert not list((tmp_path / "RapidOcr").glob("x.onnx*"))


def test_a_file_over_the_cap_is_refused(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(hub, "FILE_MAX_BYTES", 4)
    with pytest.raises(ValueError, match="larger than"):
        hub.fetch_file(lambda u, timeout: _Body(b"12345"), tmp_path / "RapidOcr", "x.onnx", OCR_URL, "0" * 64)
    assert not list((tmp_path / "RapidOcr").glob("x.onnx*"))


@pytest.mark.parametrize("target, allowed", [
    ("https://cdn.example-modelscope.com/x.onnx", True),   # another HTTPS host: the SHA-256 decides
    ("http://www.modelscope.cn/x.onnx", False),
    ("ftp://www.modelscope.cn/x.onnx", False),
])
def test_every_redirect_must_stay_https(target, allowed) -> None:
    import urllib.request
    handler = hub.HttpsOnlyRedirects()
    request = urllib.request.Request(OCR_URL)
    if allowed:
        assert handler.redirect_request(request, None, 302, "Found", {}, target).full_url == target
    else:
        with pytest.raises(ValueError, match="refused redirect"):
            handler.redirect_request(request, None, 302, "Found", {}, target)


def test_download_arguments_split_repos_and_files() -> None:
    pairs, files = hub.parse_download(["org/a=main", "--file", f"x.onnx={OCR_URL}={'a' * 64}"])
    assert pairs == [("org/a", "main")] and files == [("x.onnx", OCR_URL, "a" * 64)]


# Ubuntu U3: the Linux models set (RapidOCR files, readiness, manifest, OCR self-test).
def test_the_ocr_files_are_what_the_installed_docling_resolves(tmp_path) -> None:
    """A lock bump that changes RapidOCR's files fails here (Docling private API, design Risks).
    In a child process with HOME in tmp: importing Docling writes caches under HOME."""
    probe = (
        "from pathlib import Path\n"
        "import docling.models.stages.ocr.rapid_ocr_model as rapid\n"
        "spec = rapid._resolve_rapidocr('ch', 'onnxruntime')\n"
        "artifacts = rapid._rapidocr_artifacts(Path('/x') / rapid.RapidOcrModel._model_repo_folder,\n"
        "    rapid._backend_to_engine_type('onnxruntime'), spec.ppocr_version, spec.rapidocr_code,\n"
        "    model_size=rapid._RAPIDOCR_MODEL_TYPE)\n"
        "print(repr({str(dest): url for a in artifacts.values() for dest, url in a.files.items()}))\n"
    )
    found = subprocess.run([sys.executable, "-I", "-c", probe], capture_output=True, text=True,
                           env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "HF_HUB_OFFLINE": "1"})
    assert found.returncode == 0, found.stderr[-2000:]
    resolved = eval(found.stdout.strip().splitlines()[-1])
    assert {f"/x/{cm.OCR_FOLDER}/{name}": url for name, url, _digest in SHIPPED_OCR_FILES} == resolved


def test_the_ocr_hashes_match_the_locked_rapidocr() -> None:
    import importlib.util

    import yaml

    package = Path(importlib.util.find_spec("rapidocr").submodule_search_locations[0])
    table = yaml.safe_load((package / "default_models.yaml").read_text(encoding="utf-8"))
    pinned = {}
    for versions in table["onnxruntime"].values():
        for kinds in versions.values():
            if isinstance(kinds, dict):
                pinned.update({entry["model_dir"]: entry["SHA256"] for entry in kinds.values()
                               if isinstance(entry, dict) and "model_dir" in entry})
    for _name, url, digest in SHIPPED_OCR_FILES:
        assert url.startswith("https://www.modelscope.cn/models/RapidAI/RapidOCR/resolve/v3.10.0/")
        assert pinned[url] == digest


@pytest.mark.asyncio
async def test_on_linux_the_download_asks_for_the_ocr_files_and_records_them(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(cm, "_ocr_needed", lambda: True)
    home = tmp_path / "home"
    await download_models(home, hub=fake_hub(tmp_path), self_test=passes)
    calls = (tmp_path / "hub-calls.txt").read_text()
    for name, url, digest in cm.OCR_FILES:
        assert f"--file {name}={url}={digest}" in calls
    manifest = json.loads((models_dir(home) / cm.MANIFEST_NAME).read_text())
    assert {"repo_id": "RapidAI/RapidOCR", "revision": "v3.10.0"}.items() <= manifest["models"][-1].items()
    assert ready_models_dir(home) == models_dir(home)
    rows = {row.repo_id: row for row in installed_models(home)}
    assert (rows[cm.OCR_SOURCE].revision, rows[cm.OCR_SOURCE].default) == (cm.OCR_REVISION, True)
    assert rows[cm.OCR_SOURCE].size_bytes == sum(len(ocr_bytes(name)) for name, _u, _d in cm.OCR_FILES)


@pytest.mark.asyncio
async def test_on_macos_the_download_asks_for_no_ocr_file(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(cm, "_ocr_needed", lambda: False)
    home = tmp_path / "home"
    await download_models(home, hub=fake_hub(tmp_path), self_test=passes)
    assert "--file" not in (tmp_path / "hub-calls.txt").read_text()
    manifest = json.loads((models_dir(home) / cm.MANIFEST_NAME).read_text())
    assert cm.OCR_SOURCE not in [m["repo_id"] for m in manifest["models"]]
    assert cm.OCR_SOURCE not in [row.repo_id for row in installed_models(home)]


def test_on_linux_a_set_without_good_ocr_files_is_not_ready(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(cm, "_ocr_needed", lambda: True)
    home = tmp_path / "home"
    target = marker_only_install(home)
    assert ready_models_dir(home) is None  # copied from macOS: no RapidOcr folder
    (target / "RapidOcr").mkdir()
    for name, _url, _digest in cm.OCR_FILES:
        (target / "RapidOcr" / name).write_bytes(b"tampered")
    assert ready_models_dir(home) is None
    monkeypatch.setattr(cm, "OCR_FILES", tuple((name, url, hashlib.sha256(b"tampered").hexdigest())
                                               for name, url, _ in cm.OCR_FILES))
    assert ready_models_dir(home) == target  # no cache clear: the digest is part of the check


def test_on_linux_an_ocr_file_that_is_a_link_is_not_ready(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(cm, "_ocr_needed", lambda: True)
    home = tmp_path / "home"
    target = old_install(home)
    victim = target / cm.OCR_FOLDER / cm.OCR_FILES[0][0]
    good = tmp_path / "elsewhere.onnx"
    good.write_bytes(victim.read_bytes())
    victim.unlink()
    victim.symlink_to(good)
    assert ready_models_dir(home) is None


def test_on_linux_an_in_place_change_is_rehashed_without_a_restart(tmp_path, monkeypatch) -> None:
    """Codex review #3: an in-place write keeps the folder's mtime; the cache is per file."""
    monkeypatch.setattr(cm, "_ocr_needed", lambda: True)
    home = tmp_path / "home"
    target = old_install(home)
    assert ready_models_dir(home) == target
    victim = target / cm.OCR_FOLDER / cm.OCR_FILES[-1][0]
    good = victim.read_bytes()
    with victim.open("r+b") as handle:  # same size, one byte flipped, folder mtime unchanged
        handle.seek(0)
        handle.write(bytes([good[0] ^ 0xFF]))
    assert ready_models_dir(home) is None
    victim.write_bytes(good)
    assert ready_models_dir(home) == target


def test_on_macos_readiness_is_unchanged(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(cm, "_ocr_needed", lambda: False)
    assert ready_models_dir(tmp_path / "h") is None
    target = marker_only_install(tmp_path / "h")
    assert ready_models_dir(tmp_path / "h") == target


@pytest.mark.asyncio
async def test_on_linux_a_rejected_ocr_download_keeps_the_verified_set(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(cm, "_ocr_needed", lambda: True)
    home = tmp_path / "home"
    target = old_install(home)
    rejecting = fake_hub(tmp_path, body=(
        "if '--file' in sys.argv:\n"
        "    print(json.dumps({'error': 'ValueError: PP-OCRv6_rec_small.onnx: SHA-256 mismatch'}))\n"
        "    raise SystemExit(1)\n"
    ))
    await download_models(home, hub=rejecting, self_test=passes)
    assert ready_models_dir(home) == target and (target / "old.bin").exists()
    assert "SHA-256 mismatch" in models_state(home).notice


@pytest.mark.asyncio
@pytest.mark.parametrize("ocr, verdict", [
    (("converted", None, b"Delibra OCR self-test page The quick brown fox"), None),
    (("converted", None, b"Delibra OCR self-test page"), "self-test failed: the OCR test page was not read"),
    (("converted", "no text found; the file may be scanned images", b"Delibra quick brown fox"),
     "self-test failed: the OCR test page was not read"),
    (("failed", "converter error: RuntimeError", None), "self-test failed: the OCR test page was not read"),
])
async def test_on_linux_the_self_test_needs_the_ocr_page_read(tmp_path, monkeypatch, ocr, verdict) -> None:
    import app.doc_convert as dc

    monkeypatch.setattr(cm, "_ocr_needed", lambda: True)
    seen: list[str] = []

    async def fake_convert(staged, **kwargs):
        seen.append(staged.name)
        if staged.name == "selftest-ocr.pdf":
            return dc.ConvertResult(ocr[0], ocr[1], ocr[2], "pdf")
        return dc.ConvertResult("converted", None, b"checks that the PDF models load | Alpha |", "pdf")

    monkeypatch.setattr(dc, "convert_file", fake_convert)
    assert await cm.run_self_test(tmp_path, tmp_path / "models") == verdict
    assert seen == ["selftest.pdf", "selftest-ocr.pdf"]


def test_a_cached_ocr_verdict_still_sees_a_later_write(tmp_path, monkeypatch) -> None:
    """Once a file is older than the racy window its verdict is cached (no rehash per page
    load), and a later in-place write gives it a new key."""
    monkeypatch.setattr(cm, "_ocr_needed", lambda: True)
    home = tmp_path / "home"
    target = old_install(home)
    victim = target / cm.OCR_FOLDER / cm.OCR_FILES[-1][0]
    old = victim.stat().st_mtime_ns - 3_600 * 10**9
    os.utime(victim, ns=(old, old))  # last written an hour ago
    real_now = cm.time.time_ns
    monkeypatch.setattr(cm.time, "time_ns", lambda: real_now() + 10 * 10**9)  # ctime too is old by then
    hashed: list[Path] = []
    real_hash = cm._file_sha256
    monkeypatch.setattr(cm, "_file_sha256", lambda path: hashed.append(path) or real_hash(path))
    assert ready_models_dir(home) == target and ready_models_dir(home) == target
    assert hashed.count(victim) == 1  # cached after the first check
    good = victim.read_bytes()
    with victim.open("r+b") as handle:  # its mtime moves from an hour ago to now
        handle.write(bytes([good[0] ^ 0xFF]))
    assert ready_models_dir(home) is None


def test_a_just_written_ocr_file_is_hashed_on_every_check(tmp_path, monkeypatch) -> None:
    """Linux file times move per kernel tick: a write in the same tick as the last change
    keeps (size, mtime, ctime), so a verdict on a file changed in the last seconds is not
    cached (git's racy-entry rule)."""
    monkeypatch.setattr(cm, "_ocr_needed", lambda: True)
    home = tmp_path / "home"
    target = old_install(home)
    hashed: list[Path] = []
    real_hash = cm._file_sha256
    monkeypatch.setattr(cm, "_file_sha256", lambda path: hashed.append(path) or real_hash(path))
    assert ready_models_dir(home) == target and ready_models_dir(home) == target
    assert hashed.count(target / cm.OCR_FOLDER / cm.OCR_FILES[-1][0]) == 2
    assert cm._OCR_VERIFIED == {}

