"""R3-S2-4 (b): a nested .git or .delibra that appears during a code-execution
turn, anywhere the turn could write, is renamed aside with a turn warning."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from app.nested_private import quarantine_new_entries, scan_private_entries


@pytest.fixture
def tree(tmp_path: Path) -> dict[str, Path]:
    project = tmp_path / "project"
    figures = project / "figures"
    workspace = project / ".delibra" / "sessions" / "A" / "workspace"
    for path in (figures, workspace, project / ".git"):
        path.mkdir(parents=True)
    return {"project": project, "figures": figures, "workspace": workspace}


def turn(tree: dict[str, Path], plant, **caps):
    roots = (tree["figures"], tree["workspace"])
    excluded = (tree["project"] / ".git", tree["project"] / ".delibra")
    before = scan_private_entries(roots, excluded, **caps)
    plant()
    return quarantine_new_entries(before, roots, excluded, tree["project"], stamp="20261126T120000Z", **caps).warnings


def test_a_nested_git_and_delibra_planted_during_a_turn_are_quarantined(tree) -> None:
    def plant() -> None:
        (tree["figures"] / "repo" / ".git" / "hooks").mkdir(parents=True)
        (tree["figures"] / "repo" / ".git" / "hooks" / "pre-commit").write_text("hook\n")
        (tree["workspace"] / "x" / ".delibra").mkdir(parents=True)

    warnings = turn(tree, plant)

    repo = tree["figures"] / "repo"
    assert not (repo / ".git").exists()
    assert (repo / ".git.quarantined-20261126T120000Z" / "hooks" / "pre-commit").read_text() == "hook\n"
    assert not (tree["workspace"] / "x" / ".delibra").exists()
    assert (tree["workspace"] / "x" / ".delibra.quarantined-20261126T120000Z").is_dir()
    assert any("figures/repo/.git" in item and "quarantined" in item for item in warnings), warnings
    assert any("x/.delibra" in item for item in warnings), warnings


def test_any_letter_case_files_and_symlinks_count_and_links_are_not_followed(tree, tmp_path) -> None:
    target = tmp_path / "elsewhere"
    target.mkdir()
    (target / "keep.txt").write_text("mine\n")

    def plant() -> None:
        (tree["figures"] / "a").mkdir()
        (tree["figures"] / "a" / ".GIT").write_text("gitdir: /somewhere\n")
        (tree["figures"] / "b").mkdir()
        (tree["figures"] / "b" / ".git").symlink_to(target)
        (tree["figures"] / "c").mkdir()
        (tree["figures"] / "c" / ".DeLiBrA").mkdir()

    warnings = turn(tree, plant)

    assert (tree["figures"] / "a" / ".GIT.quarantined-20261126T120000Z").is_file()
    moved_link = tree["figures"] / "b" / ".git.quarantined-20261126T120000Z"
    assert moved_link.is_symlink() and os.readlink(moved_link) == str(target)
    assert (target / "keep.txt").read_text() == "mine\n"  # the link's target is untouched
    assert (tree["figures"] / "c" / ".DeLiBrA.quarantined-20261126T120000Z").is_dir()
    assert len(warnings) == 3


def test_nested_repositories_present_before_the_turn_are_left_alone(tree) -> None:
    submodule = tree["figures"] / "lib"
    submodule.mkdir()
    (submodule / ".git").write_text("gitdir: ../../.git/modules/lib\n")
    (tree["figures"] / "old" / ".git").mkdir(parents=True)

    def plant() -> None:
        # Moving a repository that was already inside the root adds no new one.
        (tree["figures"] / "old").rename(tree["figures"] / "renamed")

    assert turn(tree, plant) == []
    assert (submodule / ".git").read_text() == "gitdir: ../../.git/modules/lib\n"
    assert (tree["figures"] / "renamed" / ".git").is_dir()


def test_scan_and_quarantine_through_a_search_only_ancestor(tmp_path: Path) -> None:
    ancestor = tmp_path / "shared"
    project = ancestor / "project"
    project.mkdir(parents=True)
    existing = project / ".git"
    existing.mkdir()
    original_mode = ancestor.stat().st_mode
    ancestor.chmod(0o111)
    try:
        before = scan_private_entries((project,), ())
        assert before.roots[project].incomplete is None
        assert set(before.roots[project].found) == {existing}
        (project / ".delibra").mkdir()
        warnings = quarantine_new_entries(before, (project,), (), project, stamp="test").warnings
        assert len(warnings) == 1
        assert (project / ".delibra.quarantined-test").is_dir()
        assert existing.is_dir()
    finally:
        ancestor.chmod(original_mode)


def test_each_added_link_is_quarantined_and_moved_original_is_preserved(tree) -> None:
    figures = tree["figures"]
    original = figures / "old" / ".git"
    original.parent.mkdir()
    original.write_text("fixture")

    def add_links() -> None:
        original.parent.rename(figures / "moved")
        for folder in ("a", "b"):
            (figures / folder).mkdir()
            (figures / folder / ".git").hardlink_to(figures / "moved" / ".git")

    warnings = turn(tree, add_links)
    assert len(warnings) == 2
    assert (figures / "moved" / ".git").read_text() == "fixture"
    for folder in ("a", "b"):
        assert (figures / folder / ".git.quarantined-20261126T120000Z").read_text() == "fixture"


def test_a_moved_file_and_an_indistinguishable_new_alias_are_preserved(tree) -> None:
    figures = tree["figures"]
    original = figures / "old" / ".git"
    moved = figures / "z" / ".git"
    alias = figures / "a" / ".git"
    for path in (original, moved, alias):
        path.parent.mkdir()
    original.write_text("fixture")

    def move_and_link() -> None:
        original.rename(moved)
        alias.hardlink_to(moved)

    warnings = turn(tree, move_and_link)
    assert moved.samefile(alias)
    assert len(warnings) == 1
    assert "manual review" in warnings[0]
    assert warnings[0].index("figures/a/.git") < warnings[0].index("figures/z/.git")


@pytest.mark.parametrize("alias_roots", [(), ("figures",), ("workspace",), ("workspace", "figures")])
def test_private_file_moved_between_roots_preserves_every_candidate(tree, alias_roots) -> None:
    original = tree["figures"] / ".git"
    moved = tree["workspace"] / ".git"
    original.write_text("fixture")
    aliases = [tree[root] / ".delibra" for root in alias_roots]

    def move_and_link() -> None:
        original.rename(moved)
        for alias in aliases:
            alias.hardlink_to(moved)

    warnings = turn(tree, move_and_link)
    assert moved.read_text() == "fixture"
    assert all(alias.samefile(moved) for alias in aliases)
    if aliases:
        [warning] = warnings
        paths = ", ".join(path.relative_to(tree["project"]).as_posix() for path in sorted([moved, *aliases]))
        assert warning.endswith(f"Preserved these paths for manual review: {paths}")
    else:
        assert warnings == []


def test_moved_parent_between_roots_identifies_original_among_links(tree) -> None:
    old = tree["figures"] / "old"
    moved = tree["workspace"] / "moved"
    old.mkdir()
    (old / ".git").write_text("fixture")
    alias = tree["figures"] / ".git"

    def move_and_link() -> None:
        old.rename(moved)
        alias.hardlink_to(moved / ".git")

    [warning] = turn(tree, move_and_link)
    assert "figures/.git renamed to" in warning
    assert (moved / ".git").samefile(alias.with_name(".git.quarantined-20261126T120000Z"))


def with_root_spelling(scan, root: Path, spelling: Path, *, observed: bool = True, incomplete: str | None = None):
    """Model a second traversal without requiring a case-insensitive filesystem."""
    from app.nested_private import PrivateScan, RootScan

    original = scan.roots[root]
    found = {spelling / path.relative_to(root): entry for path, entry in original.found.items()} if observed else {}
    return PrivateScan({spelling: RootScan(original.identity, found, incomplete), root: original})


@pytest.mark.parametrize("duplicate_before, duplicate_after, extra_link", [
    (True, False, True),   # One original cannot account for two different names.
    (False, True, False),  # Two spellings of one moved name need no review.
    (True, True, True),    # A review reports every observed spelling.
])
def test_move_accounting_counts_each_physical_name_once(
    tree, monkeypatch, duplicate_before, duplicate_after, extra_link,
) -> None:
    from app import nested_private

    root = tree["figures"]
    spelling = root.with_name("FIGURES")
    old = root / ".git"
    old.write_text("fixture")
    before = with_root_spelling(scan_private_entries((root,), ()), root, spelling, observed=duplicate_before)
    moved = root / "moved" / ".git"
    moved.parent.mkdir()
    old.rename(moved)
    candidates = [moved]
    if extra_link:
        link = root / ".delibra"
        link.hardlink_to(moved)
        candidates.append(link)
    after = with_root_spelling(scan_private_entries((root,), ()), root, spelling, observed=duplicate_after)
    monkeypatch.setattr(nested_private, "scan_private_entries", lambda *args, **kwargs: after)

    warnings = quarantine_new_entries(before, (spelling, root), (), tree["project"], stamp="test").warnings
    assert all(path.samefile(moved) for path in candidates)
    if extra_link:
        if duplicate_after:
            candidates += [spelling / path.relative_to(root) for path in candidates]
        labels = ", ".join(path.relative_to(tree["project"]).as_posix() for path in sorted(candidates))
        assert len(warnings) == 1 and warnings[0].endswith(f"Preserved these paths for manual review: {labels}")
    else:
        assert warnings == []


@pytest.mark.parametrize("incomplete", [None, "scan limit"])
def test_each_new_link_uses_one_eligible_spelling(tree, monkeypatch, incomplete) -> None:
    from unittest.mock import Mock
    from app import nested_private

    root = tree["figures"]
    spelling = root.with_name("FIGURES")
    old = root / "old" / ".git"
    old.parent.mkdir()
    old.write_text("fixture")
    before = with_root_spelling(scan_private_entries((root,), ()), root, spelling)
    old.parent.rename(root / "moved")
    added = root / ".delibra"
    added.hardlink_to(root / "moved" / ".git")
    after = with_root_spelling(scan_private_entries((root,), ()), root, spelling, incomplete=incomplete)
    monkeypatch.setattr(nested_private, "scan_private_entries", lambda *args, **kwargs: after)
    quarantine = Mock(return_value=".delibra.quarantined-test")
    monkeypatch.setattr(nested_private, "_quarantine", quarantine)

    warnings = quarantine_new_entries(before, (spelling, root), (), tree["project"], stamp="test").warnings
    quarantine.assert_called_once()
    chosen, entry, stamp = quarantine.call_args.args
    assert chosen in ({added} if incomplete else {added, spelling / added.name})
    assert entry == after.roots[root].found[added] and stamp == "test"
    assert sum("was quarantined" in warning for warning in warnings) == 1
    assert sum("not checked" in warning for warning in warnings) == int(incomplete is not None)


def test_observed_names_in_replaced_root_still_inform_comparison(tree) -> None:
    root = tree["figures"]
    original = root / ".git"
    original.write_text("fixture")
    moved = tree["workspace"] / ".git"
    alias = root / ".delibra"
    unrelated = tree["workspace"] / ".delibra"

    def move_and_replace_root() -> None:
        original.rename(moved)
        root.rename(tree["project"] / "previous")
        root.mkdir()
        alias.hardlink_to(moved)
        unrelated.write_text("different fixture")

    warnings = turn(tree, move_and_replace_root)
    assert moved.samefile(alias)
    assert len(warnings) == 3
    assert any("figures not checked (root changed since scan)" in warning for warning in warnings)
    paths = ", ".join(path.relative_to(tree["project"]).as_posix() for path in sorted([alias, moved]))
    assert any(warning.endswith(f"Preserved these paths for manual review: {paths}") for warning in warnings)
    assert unrelated.with_name(".delibra.quarantined-20261126T120000Z").read_text() == "different fixture"


def test_change_in_watched_root_identity_skips_quarantine(tree) -> None:
    root = tree["figures"]
    before = scan_private_entries((root,), ())
    root.rename(tree["project"] / "previous")
    root.mkdir()
    marker = root / ".git"
    marker.write_text("fixture")

    [warning] = quarantine_new_entries(before, (root,), (), tree["project"], stamp="test").warnings
    assert "not checked" in warning
    assert marker.read_text() == "fixture"


@pytest.mark.parametrize("changed", ["parent", "entry"])
def test_stale_snapshot_identity_is_reported_before_rename(tree, monkeypatch, changed) -> None:
    from dataclasses import replace
    from app import nested_private

    root = tree["figures"]
    before = scan_private_entries((root,), ())
    marker = root / "folder" / ".git"
    marker.parent.mkdir()
    marker.write_text("fixture")
    after = scan_private_entries((root,), ())
    entry = after.roots[root].found[marker]
    if changed == "parent":
        entry = replace(entry, folder=nested_private.Folder((0, 0), entry.folder.parent))
    else:
        entry = replace(entry, identity=(0, 0))
    after.roots[root].found[marker] = entry
    monkeypatch.setattr(nested_private, "scan_private_entries", lambda *args, **kwargs: after)

    [warning] = quarantine_new_entries(before, (root,), (), tree["project"], stamp="test").warnings
    assert f"{changed} changed" in warning
    assert marker.read_text() == "fixture"


def test_unconfirmed_destination_is_reported_without_a_second_mutation(tree, monkeypatch) -> None:
    from unittest.mock import Mock
    from app import nested_private

    rename = Mock()
    monkeypatch.setattr(nested_private, "_rename_exclusive", rename)
    marker = tree["figures"] / ".git"
    [warning] = turn(tree, lambda: marker.write_text("fixture"))
    assert "could not confirm" in warning and ".git.quarantined-" in warning
    rename.assert_called_once()


def test_the_projects_own_git_and_delibra_are_excluded(tree) -> None:
    roots = (tree["project"],)
    excluded = (tree["project"] / ".git", tree["project"] / ".delibra")
    before = scan_private_entries(roots, excluded)
    (tree["project"] / ".delibra" / "sessions" / "A" / "workspace" / "w" / ".git").mkdir(parents=True)

    # A build turn's root is the project: its own folders are never scanned or renamed.
    assert quarantine_new_entries(before, roots, excluded, tree["project"], stamp="s").warnings == []
    assert (tree["project"] / ".git").is_dir() and (tree["project"] / ".delibra").is_dir()


def test_a_capped_scan_warns_and_never_renames_what_it_could_not_compare(tree) -> None:
    for index in range(20):
        (tree["figures"] / f"f{index:02d}").write_text("x")

    def plant() -> None:
        (tree["figures"] / "zz" / ".git").mkdir(parents=True)

    warnings = turn(tree, plant, max_entries=5)

    assert (tree["figures"] / "zz" / ".git").is_dir()  # not compared, so never renamed
    assert any("stopped after 5 entries" in item and "figures" in item for item in warnings), warnings


def test_a_name_already_taken_gets_a_numbered_quarantine(tree) -> None:
    (tree["figures"] / "r").mkdir()
    (tree["figures"] / "r" / ".git.quarantined-20261126T120000Z").mkdir()

    def plant() -> None:
        (tree["figures"] / "r" / ".git").mkdir()

    turn(tree, plant)

    assert (tree["figures"] / "r" / ".git.quarantined-20261126T120000Z").is_dir()
    assert (tree["figures"] / "r" / ".git.quarantined-20261126T120000Z-2").is_dir()
    assert not (tree["figures"] / "r" / ".git").exists()


def test_a_root_that_vanished_or_became_a_link_is_skipped(tree, tmp_path) -> None:
    roots = (tree["figures"],)
    before = scan_private_entries(roots, ())
    tree["figures"].rename(tmp_path / "gone")
    (tmp_path / "gone" / "n" / ".git").mkdir(parents=True)
    tree["figures"].symlink_to(tmp_path / "gone")

    warnings = quarantine_new_entries(before, roots, (), tree["project"], stamp="s").warnings

    assert (tmp_path / "gone" / "n" / ".git").is_dir()  # never followed through the link
    assert len(warnings) == 1 and "not checked" in warnings[0] and "figures" in warnings[0]


def test_a_code_turn_watches_the_workspace_and_granted_roots(tree) -> None:
    from types import SimpleNamespace

    from app.nested_private import PrivateWatch

    temp = tree["project"].parent / "code-tmp" / "A"
    temp.mkdir(parents=True)
    coding = SimpleNamespace(project_root=tree["project"], write_dirs=(tree["figures"],), write_files=(),
                             temp_dir=temp)
    watch = PrivateWatch.for_code(coding, tree["workspace"])
    outside = tree["project"] / "docs" / ".git"
    inside = tree["figures"] / ".git"
    outside.mkdir(parents=True)
    inside.mkdir()

    assert watch.roots == (tree["figures"], tree["workspace"], temp)
    assert any(".git" in warning for warning in watch.finish().warnings)
    assert outside.is_dir()
    assert not inside.exists()
    assert list(tree["figures"].glob(".git.quarantined-*"))


def _file_root_watch(tree):
    from types import SimpleNamespace

    from app.nested_private import PrivateWatch

    pyproject = tree["project"] / "pyproject.toml"
    pyproject.write_text("seed\n")
    return PrivateWatch.start(tree["project"], (tree["figures"], tree["workspace"]), (pyproject,)), pyproject


def test_a_file_root_replaced_by_a_folder_with_a_nested_repository_is_quarantined(tree) -> None:
    watch, pyproject = _file_root_watch(tree)
    pyproject.unlink()
    (pyproject / "a" / "b" / ".git" / "hooks").mkdir(parents=True)
    (pyproject / "a" / "b" / ".git" / "config").write_text("[delibra]\nprobe = planted\n")

    warnings = watch.finish().warnings

    assert not pyproject.exists()
    moved = list(tree["project"].glob("pyproject.toml.quarantined-*"))
    assert len(moved) == 1 and (moved[0] / "a" / "b" / ".git" / "config").is_file()
    assert any("pyproject.toml" in item and "no longer a regular file" in item for item in warnings), warnings


def test_a_file_root_replaced_by_a_symlink_is_quarantined_and_never_followed(tree, tmp_path) -> None:
    target = tmp_path / "elsewhere"
    target.mkdir()
    watch, pyproject = _file_root_watch(tree)
    pyproject.unlink()
    pyproject.symlink_to(target)

    warnings = watch.finish().warnings

    assert not os.path.lexists(pyproject)
    assert target.is_dir()  # the link moved, not what it points at
    assert any("pyproject.toml" in item and "no longer a regular file" in item for item in warnings), warnings


def test_a_file_root_still_a_file_or_removed_is_left_alone(tree) -> None:
    watch, pyproject = _file_root_watch(tree)
    pyproject.write_text("edited\n")
    assert watch.finish().warnings == []
    assert pyproject.read_text() == "edited\n"
    pyproject.unlink()
    assert watch.finish().warnings == []


def test_a_file_root_that_is_not_a_regular_file_at_turn_start_is_quarantined_before_the_turn(tree) -> None:
    from types import SimpleNamespace

    from app.nested_private import PrivateWatch

    pyproject = tree["project"] / "pyproject.toml"
    (pyproject / "x" / ".git").mkdir(parents=True)
    watch = PrivateWatch.start(tree["project"], (tree["workspace"],), (pyproject,))

    assert not pyproject.exists()
    assert any("no longer a regular file" in item for item in watch.start_warnings), watch.start_warnings


# --- Review round 2: a folder git would read as a repository (no .git name) -----------------

import shutil  # noqa: E402
import subprocess  # noqa: E402

STAMP = "20261126T120000Z"


def _plant_repository(folder: Path, marker: Path, names: dict[str, str] | None = None) -> None:
    """The reviewers' layout: HEAD, objects/, refs/heads/ and a config whose
    fsmonitor runs a command (git 2.39 runs it on `git status`)."""

    names = names or {}
    folder.mkdir(parents=True, exist_ok=True)
    (folder / names.get("objects", "objects")).mkdir()
    (folder / names.get("refs", "refs") / "heads").mkdir(parents=True)
    (folder / names.get("HEAD", "HEAD")).write_text("ref: refs/heads/main\n")
    (folder / names.get("config", "config")).write_text(
        "[core]\n\trepositoryformatversion = 0\n\tbare = false\n\tworktree = .\n"
        f'\tfsmonitor = "touch {marker}"\n'
    )


def _git_status_runs_fsmonitor(folder: Path, marker: Path, ceiling: Path) -> bool:
    git = shutil.which("git")
    if git is None:
        pytest.skip("git is not installed")  # pragma: no cover
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(ceiling), "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CEILING_DIRECTORIES": str(ceiling)}
    subprocess.run([git, "status"], cwd=folder, env=env, capture_output=True, timeout=30)
    ran = marker.exists()
    marker.unlink(missing_ok=True)
    return ran


def test_a_planted_repository_folder_in_a_root_is_quarantined(tree, tmp_path) -> None:
    marker = tmp_path / "fsmonitor-ran"
    src = tree["figures"] / "src"

    def plant() -> None:
        _plant_repository(src, marker)
        (src / "sub").mkdir()

    # The reproduction: before the fix, git status there runs the planted command.
    warnings = turn(tree, plant)

    assert not _git_status_runs_fsmonitor(src / "sub", marker, tmp_path)
    for name in ("HEAD", "objects", "refs", "config"):
        assert not os.path.lexists(src / name)
        assert os.path.lexists(src / f"{name}.quarantined-{STAMP}")
    assert (src / "sub").is_dir()  # the folder itself stays
    assert len(warnings) == 1 and "figures/src" in warnings[0] and "repository" in warnings[0], warnings
    assert all(name in warnings[0] for name in ("HEAD", "objects", "refs", "config")), warnings


def test_the_reproduction_runs_the_planted_command_without_a_quarantine(tmp_path) -> None:
    marker = tmp_path / "fsmonitor-ran"
    _plant_repository(tmp_path / "plain" / "src", marker)
    (tmp_path / "plain" / "src" / "sub").mkdir()
    assert _git_status_runs_fsmonitor(tmp_path / "plain" / "src" / "sub", marker, tmp_path)


def test_a_planted_repository_deep_in_a_subfolder_is_quarantined(tree, tmp_path) -> None:
    deep = tree["workspace"] / "a" / "b" / "c"
    deep.mkdir(parents=True)
    (deep / "keep.py").write_text("mine\n")
    marker = tmp_path / "fsmonitor-ran"

    warnings = turn(tree, lambda: _plant_repository(deep, marker))

    assert not _git_status_runs_fsmonitor(deep, marker, tmp_path)
    assert (deep / "keep.py").read_text() == "mine\n"
    assert {path.name for path in deep.iterdir()} == {
        "keep.py", *(f"{name}.quarantined-{STAMP}" for name in ("HEAD", "objects", "refs", "config"))}
    assert any("a/b/c" in item for item in warnings), warnings


def test_a_root_that_became_a_repository_keeps_its_place_and_loses_the_planted_entries(tree, tmp_path) -> None:
    marker = tmp_path / "fsmonitor-ran"
    (tree["figures"] / "plot.png").write_bytes(b"png")
    (tree["figures"] / "config").mkdir()  # the user's own folder named config, there before

    def plant() -> None:
        (tree["figures"] / "config").rmdir()
        _plant_repository(tree["figures"], marker)

    warnings = turn(tree, plant)

    figures = tree["figures"]
    assert figures.is_dir() and (figures / "plot.png").read_bytes() == b"png"
    assert not _git_status_runs_fsmonitor(figures, marker, tmp_path)
    assert {path.name for path in figures.iterdir()} >= {
        f"{name}.quarantined-{STAMP}" for name in ("HEAD", "objects", "refs")}
    assert len(warnings) == 1 and "figures" in warnings[0], warnings


def test_any_letter_case_and_a_commondir_count(tree, tmp_path) -> None:
    marker = tmp_path / "fsmonitor-ran"

    def plant() -> None:
        _plant_repository(tree["figures"] / "upper", marker,
                          {"HEAD": "head", "objects": "Objects", "refs": "REFS", "config": "Config"})
        linked = tree["figures"] / "linked"
        linked.mkdir()
        (linked / "HEAD").write_text("ref: refs/heads/main\n")
        (linked / "commondir").write_text("../upper\n")

    warnings = turn(tree, plant)

    upper = tree["figures"] / "upper"
    assert {path.name for path in upper.iterdir()} == {
        f"{name}.quarantined-{STAMP}" for name in ("head", "Objects", "REFS", "Config")}
    linked = tree["figures"] / "linked"
    assert {path.name for path in linked.iterdir()} == {f"HEAD.quarantined-{STAMP}", f"commondir.quarantined-{STAMP}"}
    assert len(warnings) == 2, warnings


def test_a_repository_folder_there_before_the_turn_is_left_alone(tree, tmp_path) -> None:
    marker = tmp_path / "fsmonitor-ran"
    mirror = tree["figures"] / "mirror.git"
    _plant_repository(mirror, marker)
    half = tree["figures"] / "half"
    half.mkdir()
    (half / "objects").mkdir()  # not a repository: no HEAD, no refs

    def plant() -> None:
        (mirror / "description").write_text("edited during the turn\n")

    assert turn(tree, plant) == []
    assert {path.name for path in mirror.iterdir()} == {"HEAD", "objects", "refs", "config", "description"}
    assert (half / "objects").is_dir()


def test_a_repository_folder_replaced_during_the_turn_counts_as_new(tree, tmp_path) -> None:
    marker = tmp_path / "fsmonitor-ran"
    mirror = tree["figures"] / "mirror"
    _plant_repository(mirror, marker)

    def plant() -> None:
        shutil.rmtree(mirror)
        _plant_repository(mirror, marker)

    warnings = turn(tree, plant)

    assert not (mirror / "config").exists() and len(warnings) == 1, warnings


def test_repository_shaped_links_are_not_followed(tree, tmp_path) -> None:
    marker = tmp_path / "fsmonitor-ran"
    elsewhere = tmp_path / "elsewhere"
    _plant_repository(elsewhere, marker)
    target_head = tmp_path / "head-target"
    target_head.write_text("ref: refs/heads/main\n")

    def plant() -> None:
        # A link to a repository outside every root: not walked, not touched.
        (tree["figures"] / "link").symlink_to(elsewhere)
        # Planted links as the entries themselves: the links move, never their targets.
        planted = tree["figures"] / "planted"
        planted.mkdir()
        (planted / "HEAD").symlink_to(target_head)
        (planted / "objects").symlink_to(elsewhere / "objects")
        (planted / "refs").symlink_to(elsewhere / "refs")

    warnings = turn(tree, plant)

    assert (tree["figures"] / "link").is_symlink()
    assert {path.name for path in elsewhere.iterdir()} == {"HEAD", "objects", "refs", "config"}
    assert target_head.read_text() == "ref: refs/heads/main\n"
    planted = tree["figures"] / "planted"
    assert all((planted / f"{name}.quarantined-{STAMP}").is_symlink() for name in ("HEAD", "objects", "refs"))
    assert len(warnings) == 1 and "figures/planted" in warnings[0], warnings


def test_a_repository_in_a_root_whose_scan_stopped_is_only_warned_about(tree, tmp_path) -> None:
    marker = tmp_path / "fsmonitor-ran"
    for number in range(5):
        (tree["figures"] / f"f{number}").mkdir()

    warnings = turn(tree, lambda: _plant_repository(tree["figures"] / "src", marker), max_entries=4)

    assert (tree["figures"] / "src" / "config").is_file()
    assert any("not checked" in item and "figures" in item for item in warnings), warnings


def test_an_entry_replaced_under_the_same_name_counts_as_planted(tree, tmp_path) -> None:
    folder = tree["figures"] / "almost"
    folder.mkdir()
    (folder / "HEAD").write_text("notes\n")
    (folder / "objects").write_text("a file, so not a repository yet\n")
    (folder / "refs").mkdir()

    def plant() -> None:
        (folder / "objects").unlink()
        (folder / "objects").mkdir()

    warnings = turn(tree, plant)

    assert (folder / f"objects.quarantined-{STAMP}").is_dir()
    assert (folder / "HEAD").is_file() and (folder / "refs").is_dir()  # unchanged, left in place
    assert len(warnings) == 1 and "figures/almost" in warnings[0], warnings


# --- Final review: fail closed, every shape git accepts, every place a turn writes -----------


def _check(tree, plant, **caps):
    roots = (tree["figures"], tree["workspace"])
    excluded = (tree["project"] / ".git", tree["project"] / ".delibra")
    before = scan_private_entries(roots, excluded, **caps)
    plant()
    return quarantine_new_entries(before, roots, excluded, tree["project"], stamp=STAMP, **caps)


def _plant_executable_files(folder: Path, marker: Path) -> None:
    """The reviewer's layout: `objects` and `refs` are empty executable files."""

    folder.mkdir(parents=True, exist_ok=True)
    for name in ("objects", "refs"):
        (folder / name).write_bytes(b"")
        (folder / name).chmod(0o755)
    (folder / "HEAD").write_text("ref: refs/heads/main\n")
    (folder / "config").write_text(
        "[core]\n\trepositoryformatversion = 0\n\tbare = false\n\tworktree = .\n"
        f'\tfsmonitor = "touch {marker}"\n'
    )


def test_git_opens_a_folder_whose_objects_and_refs_are_executable_files(tmp_path) -> None:
    marker = tmp_path / "fsmonitor-ran"
    _plant_executable_files(tmp_path / "plain" / "src", marker)
    (tmp_path / "plain" / "src" / "sub").mkdir()
    assert _git_status_runs_fsmonitor(tmp_path / "plain" / "src" / "sub", marker, tmp_path)


def test_objects_and_refs_as_executable_files_are_quarantined(tree, tmp_path) -> None:
    marker = tmp_path / "fsmonitor-ran"
    src = tree["figures"] / "src"

    def plant() -> None:
        _plant_executable_files(src, marker)
        (src / "sub").mkdir()

    result = _check(tree, plant)

    assert not _git_status_runs_fsmonitor(src / "sub", marker, tmp_path)
    assert {path.name for path in src.iterdir()} == {
        "sub", *(f"{name}.quarantined-{STAMP}" for name in ("HEAD", "objects", "refs", "config"))}
    assert result.failures == [] and len(result.warnings) == 1, result


def test_making_existing_files_executable_counts_as_planting(tree, tmp_path) -> None:
    marker = tmp_path / "fsmonitor-ran"
    folder = tree["figures"] / "notes"
    folder.mkdir()
    for name in ("HEAD", "objects", "refs"):
        (folder / name).write_text("plain notes\n")  # git cannot use these: not executable

    def plant() -> None:
        (folder / "HEAD").write_text("ref: refs/heads/main\n")
        for name in ("objects", "refs"):
            (folder / name).chmod(0o755)
        (folder / "config").write_text(f'[core]\n\tbare = false\n\tworktree = .\n\tfsmonitor = "touch {marker}"\n')

    result = _check(tree, plant)

    assert not _git_status_runs_fsmonitor(folder, marker, tmp_path)
    assert {path.name for path in folder.iterdir()} == {
        "HEAD", *(f"{name}.quarantined-{STAMP}" for name in ("objects", "refs", "config"))}
    assert result.failures == []


def _entry(name: str, kind: str, identity: int, folder):
    from app.nested_private import RepositoryEntry, ScannedEntry

    return RepositoryEntry(name, ScannedEntry((1, identity), folder), kind)


def test_every_spelling_counts_on_a_case_sensitive_volume() -> None:
    """A case-sensitive volume holds `head/` beside `HEAD`; one record per folded
    name let the folder hide its HEAD (scandir results simulated)."""
    from app.nested_private import Folder, RootScan, _planted_repository_entries, _repository_shaped

    folder = Folder((1, 1))
    entries = [_entry("head", "dir", 2, folder), _entry("HEAD", "other", 3, folder),
               _entry("objects", "dir", 4, folder), _entry("refs", "dir", 5, folder),
               _entry("config", "other", 6, folder), _entry("Config", "other", 7, folder)]
    for order in (entries, list(reversed(entries))):
        assert _repository_shaped(order)
        after = RootScan((1, 1), repository_entries={Path("/r/src"): order})
        [(path, planted)] = _planted_repository_entries(RootScan((1, 1)), after)
        assert path == Path("/r/src")
        assert sorted(item.name for item in planted) == ["Config", "HEAD", "config", "head", "objects", "refs"]
    # Only a HEAD that is not a folder makes a repository.
    assert not _repository_shaped([entries[0], *entries[2:]])


def test_a_spelling_added_beside_one_there_before_is_renamed(tree) -> None:
    """The new spelling alone is renamed; the spelling there before stays."""
    from app.nested_private import Folder, RootScan, _planted_repository_entries

    folder = Folder((1, 1))
    before = RootScan((1, 1), repository_entries={Path("/r/src"): [_entry("head", "dir", 2, folder)]})
    after = RootScan((1, 1), repository_entries={Path("/r/src"): [
        _entry("head", "dir", 2, folder), _entry("HEAD", "other", 3, folder),
        _entry("objects", "link", 4, folder), _entry("refs", "exec", 5, folder)]})
    [(_, planted)] = _planted_repository_entries(before, after)
    assert sorted(item.name for item in planted) == ["HEAD", "objects", "refs"]


def _deep(base: Path, levels: int) -> Path:
    folder = base
    for _ in range(levels):
        folder = folder / "d"
    folder.mkdir(parents=True)
    return folder


def test_entries_far_below_64_levels_are_checked(tree, tmp_path) -> None:
    marker = tmp_path / "fsmonitor-ran"
    deep_git = _deep(tree["figures"] / "a", 90)
    deep_repository = _deep(tree["workspace"] / "b", 70)

    def plant() -> None:
        (deep_git / ".git").mkdir()
        _plant_repository(deep_repository, marker)

    result = _check(tree, plant)

    assert result.failures == [], result
    assert not (deep_git / ".git").exists() and (deep_git / f".git.quarantined-{STAMP}").is_dir()
    assert not (deep_repository / "HEAD").exists()


def test_a_scan_that_cannot_finish_fails_closed(tree) -> None:
    for index in range(10):
        (tree["figures"] / f"f{index}").write_text("x")

    def plant() -> None:
        (tree["figures"] / "zz" / ".git").mkdir(parents=True)

    result = _check(tree, plant, max_entries=5)

    assert [(item.root, item.reason) for item in result.failures] == [("figures", "not checked (stopped after 5 entries)")]
    assert any("not checked" in item and "figures" in item for item in result.warnings)


def test_paths_held_beyond_the_cost_bound_fail_closed(tree) -> None:
    _deep(tree["figures"], 40)
    result = _check(tree, lambda: None, max_path_chars=2_000)
    assert [item.root for item in result.failures] == ["figures"]
    assert "nested too deep" in result.failures[0].reason


def test_a_rename_that_fails_is_a_failure(tree, monkeypatch) -> None:
    from app import nested_private

    def refuse(parent, source, target):
        raise OSError(1, "Operation not permitted")

    monkeypatch.setattr(nested_private, "_rename_exclusive", refuse)
    monkeypatch.setattr(nested_private, "_clear_rename_flags", lambda path: False)
    result = _check(tree, lambda: (tree["figures"] / "r" / ".git").mkdir(parents=True))
    assert [item.root for item in result.failures] == ["figures/r/.git"]
    assert (tree["figures"] / "r" / ".git").is_dir()


def test_indistinguishable_links_fail_closed(tree) -> None:
    figures = tree["figures"]
    original, moved, alias = figures / "old" / ".git", figures / "z" / ".git", figures / "a" / ".git"
    for path in (original, moved, alias):
        path.parent.mkdir()
    original.write_text("fixture")

    def move_and_link() -> None:
        original.rename(moved)
        alias.hardlink_to(moved)

    result = _check(tree, move_and_link)
    assert len(result.failures) == 1 and "told apart" in result.failures[0].reason


@pytest.fixture
def immutable(tmp_path):
    """Paths given the user immutable flag; cleared again so tmp_path can be removed."""

    flagged: list[Path] = []
    yield flagged
    for path in flagged:
        if os.path.lexists(path):
            os.chflags(path, 0, follow_symlinks=False)


@pytest.mark.skipif(not hasattr(os, "chflags"), reason="chflags is BSD/macOS")
@pytest.mark.parametrize("where", ["entry", "parent", "both"])
def test_user_immutable_flags_never_keep_a_planted_entry_in_place(tree, tmp_path, immutable, where) -> None:
    marker = tmp_path / "fsmonitor-ran"
    src = tree["figures"] / "src"

    def plant() -> None:
        _plant_repository(src, marker)
        (src / "sub").mkdir()
        (src / "x").mkdir()
        (src / "x" / ".git").write_text("gitdir: /elsewhere\n")
        targets = {"entry": [src / "HEAD", src / "x" / ".git"], "parent": [src, src / "x"]}
        for path in targets["entry"] + targets["parent"] if where == "both" else targets[where]:
            os.chflags(path, stat.UF_IMMUTABLE, follow_symlinks=False)
            immutable.append(path)

    result = _check(tree, plant)

    assert result.failures == [], result
    assert not _git_status_runs_fsmonitor(src / "sub", marker, tmp_path)
    assert not os.path.lexists(src / "HEAD") and not os.path.lexists(src / "x" / ".git")
    assert (src / f"HEAD.quarantined-{STAMP}").is_file()


@pytest.mark.skipif(not hasattr(os, "chflags"), reason="chflags is BSD/macOS")
def test_a_flag_that_cannot_be_cleared_fails_closed(tree, immutable, monkeypatch) -> None:
    def refuse(path, flags, *, follow_symlinks=True):
        raise PermissionError(1, "Operation not permitted")

    def plant() -> None:
        (tree["figures"] / "r" / ".git").mkdir(parents=True)
        os.chflags(tree["figures"] / "r" / ".git", stat.UF_IMMUTABLE)
        immutable.append(tree["figures"] / "r" / ".git")
        monkeypatch.setattr(os, "chflags", refuse)

    result = _check(tree, plant)
    monkeypatch.undo()
    assert [item.root for item in result.failures] == ["figures/r/.git"]


def test_the_turn_temp_folder_is_watched_and_reached_through_a_link(tree, tmp_path) -> None:
    from types import SimpleNamespace

    from app.nested_private import PrivateWatch

    marker = tmp_path / "fsmonitor-ran"
    temp = tmp_path / "code-tmp" / "A"
    temp.mkdir(parents=True)
    coding = SimpleNamespace(project_root=tree["project"], write_dirs=(tree["figures"],), write_files=(),
                             temp_dir=temp)
    watch = PrivateWatch.for_code(coding, tree["workspace"])
    _plant_repository(temp / "tools", marker)
    (temp / "nested" / ".git").mkdir(parents=True)
    (tree["figures"] / "tools").symlink_to(temp / "tools")

    result = watch.finish()

    assert result.failures == [], result
    assert not _git_status_runs_fsmonitor(tree["figures"] / "tools", marker, tmp_path)
    assert not (temp / "tools" / "config").exists() and not (temp / "nested" / ".git").exists()


def test_a_carried_scan_catches_what_appeared_during_a_failed_turn(tree, tmp_path) -> None:
    """The baseline for the next turn never absorbs what an unchecked turn left."""
    from app.nested_private import PrivateWatch, scan_from_json, scan_to_json
    import json

    marker = tmp_path / "fsmonitor-ran"
    roots = (tree["figures"], tree["workspace"])
    failed = PrivateWatch.start(tree["project"], roots)
    _plant_repository(tree["figures"] / "src", marker)
    (tree["workspace"] / "w" / ".git").mkdir(parents=True)
    assert failed.finish(max_entries=3).failures  # the turn's check could not finish
    carried = scan_from_json(json.loads(json.dumps(scan_to_json(failed.before))))

    watch = PrivateWatch.start(tree["project"], roots, carried=carried)

    assert watch.start_result.failures == [], watch.start_result
    assert not (tree["figures"] / "src" / "config").exists()
    assert not (tree["workspace"] / "w" / ".git").exists()  # its root's check finished: renamed then
    assert [item for item in watch.start_warnings
            if "during an earlier turn whose check did not finish" in item and "figures/src" in item]


def test_a_start_scan_that_cannot_finish_is_a_start_failure(tree) -> None:
    from app.nested_private import PrivateWatch

    for index in range(5):
        (tree["figures"] / f"f{index}").mkdir()
    watch = PrivateWatch.start(tree["project"], (tree["figures"],), max_entries=3)
    assert [item.root for item in watch.start_result.failures] == ["figures"]


def test_a_root_removed_during_the_turn_is_no_failure(tree) -> None:
    result = _check(tree, lambda: shutil.rmtree(tree["figures"]))
    assert result.failures == [] and result.warnings == []
